# -*- coding: utf-8 -*-
"""
Agent 主循环
"""

import json
import logging
import os
import re
import time
import threading
import asyncio
from typing import List, Dict, Any, Optional, Tuple

from app.core.bus.event_bus import event_bus
from app.agent.loop.memory import MemoryManager
from app.core.util.component_tool_registry import get_component_tool_registry
from app.agent.heuristics import AgentLoopIntegration
from app.agent.learning import LearningIntegration
from app.agent.memory.session_notes import SessionNotes
from app.agent.memory.session_compact import SessionCompactor
from app.agent.control import ControlLoop, LoopState, HardConstraintRenderer
from app.agent.control import (
    HybridController,
    HybridPhase,
    Observation,
    ThoughtParser,
    ParsedThought,
    ActionType,
    create_hybrid_controller,
)
from app.core.util.logger import set_runtime_status, get_runtime_status

from .tool_executor import (
    ToolExecutor,
    ToolDescriptionGenerator,
)
from .command_handler import CommandHandler
from .auto_hints import AutoHintManager
from .loop_controller import LoopController, detect_stream_loop
from app.core.util.error_text import describe_error as _describe_error
from app.agent.prompt import PromptBuilder, PromptDiffTracker, create_default_builder
from .loop_event_publisher import LoopEventPublisher

logger = logging.getLogger(__name__)

_TRACE_ARGS_LIMIT = 16 * 1024
_TRACE_RESULT_LIMIT = 8 * 1024
_TRACE_LIST_LIMIT = 20
_TRACE_MAX_DEPTH = 3
_TRACE_KEEP_RECENT = 20
_TRACE_FOLD_TRIGGER = 30
_TRACE_FOLD_LIMIT = 500
_TRACE_FOLD_ERROR_LIMIT = 1000
_TRACE_UNTOUCHED_KEYS = {"error", "message", "success", "status", "tool", "name", "id", "error_type"}
_CHECKPOINT_MIN_NEW = 6      # 两次检查点之间至少新增的消息数
_CHECKPOINT_INTERVAL = 5.0   # 两次检查点之间的最小间隔（秒）

_GENE_TAG_RE = re.compile(r"^\s*\[GENE:[^\]]{0,60}\]\s*\n?", re.I)


def strip_gene_tag(text: str) -> str:
    if not text:
        return text
    return _GENE_TAG_RE.sub("", text, count=1)


class _GeneTagFilter:
    _PREFIX = "[GENE:"

    def __init__(self, hold: int = 120):
        self._buf = ""
        self._hold = hold
        self._done = False

    def feed(self, text: str) -> str:
        if self._done:
            return text
        self._buf += text
        match = _GENE_TAG_RE.match(self._buf)
        if match:
            rest = self._buf[match.end():]
            self._buf = ""
            self._done = True
            return rest
        head = self._buf.lstrip().upper()
        maybe = head.startswith(self._PREFIX[:len(head)]) if len(head) <= len(self._PREFIX) \
            else head.startswith(self._PREFIX)
        if maybe and len(self._buf) <= self._hold:
            return ""
        out = self._buf
        self._buf = ""
        self._done = True
        return out

    def flush(self) -> str:
        out = self._buf
        self._buf = ""
        self._done = True
        return out


def _slim_trace_value(v, limit, flag, depth=0, key=None):
    if isinstance(v, str):
        if key in _TRACE_UNTOUCHED_KEYS or len(v) <= limit:
            return v
        flag[0] = True
        return v[:limit] + f"...[截断,原长{len(v)}]"
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    if depth >= _TRACE_MAX_DEPTH:
        flag[0] = True
        return "..."
    if isinstance(v, dict):
        return {k: _slim_trace_value(val, limit, flag, depth + 1, k) for k, val in v.items()}
    if isinstance(v, list):
        if len(v) > _TRACE_LIST_LIMIT:
            flag[0] = True
        return [_slim_trace_value(x, limit, flag, depth + 1) for x in v[:_TRACE_LIST_LIMIT]]
    s = str(v)
    if len(s) > limit:
        flag[0] = True
        return s[:limit] + f"...[截断,原长{len(s)}]"
    return s


def _slim_trace(trace: Dict, args_limit: int = None, result_limit: int = None) -> Dict:
    """工具 trace 存摘要而非完整结果：单轮内的 traces 会持有到整轮结束，大结果全量持有会撑爆内存。

    发生过截断时带 truncated 标记，调用方（save-message）据此避免把残缺结果写回记忆。
    """
    args_limit = args_limit or _TRACE_ARGS_LIMIT
    result_limit = result_limit or _TRACE_RESULT_LIMIT
    flag = [False]
    slim = {
        "tool": trace.get("tool", ""),
        "arguments": _slim_trace_value(trace.get("arguments", {}), args_limit, flag),
        "result": _slim_trace_value(trace.get("result", {}), result_limit, flag),
        "duration_ms": trace.get("duration_ms", 0),
        "success": trace.get("success", False),
    }
    if flag[0]:
        slim["truncated"] = True
    return slim


def _fold_trace(trace: Dict) -> Dict:
    """老 trace 深度折叠：留成败与定位信息，正文压到几百字符"""
    slim = _slim_trace(trace, args_limit=_TRACE_FOLD_LIMIT, result_limit=_TRACE_FOLD_LIMIT)
    result = slim.get("result")
    if isinstance(result, dict):
        err = result.get("error")
        if isinstance(err, str) and len(err) > _TRACE_FOLD_ERROR_LIMIT:
            result["error"] = err[:_TRACE_FOLD_ERROR_LIMIT] + f"...[截断,原长{len(err)}]"
            slim["truncated"] = True
    slim["folded"] = True
    return slim


def _fold_old_traces(traces: List[Dict]) -> None:
    """长任务防爆：单轮 trace 超过阈值时只保留最近 N 条完整，其余折叠（幂等）"""
    if len(traces) <= _TRACE_FOLD_TRIGGER:
        return
    cutoff = len(traces) - _TRACE_KEEP_RECENT
    for i in range(cutoff):
        if not traces[i].get("folded"):
            traces[i] = _fold_trace(traces[i])


class AgentLoop:
    """Agent 主循环"""

    def __init__(
        self,
        llm_engine,
        shell=None,
        memory: MemoryManager = None,
        three_layer_memory=None,
        tools: Dict[str, Any] = None,
        max_iterations: int = 10,
        tool_timeout: float = 900,
        session_id: str = "default",
        event_bus_instance=None,
        loop_detection_threshold: int = 3,
        enable_heuristics: bool = True,
        flash_mode: bool = False,
        enable_learning: bool = True,
        enable_hybrid: bool = True,
        intent_llm_engine=None,
        intent_enabled=True,
        undo_context=None,
        publish_runtime_status: bool = True,
    ):
        self.llm = llm_engine
        self._undo_context = undo_context
        self._intent_llm = intent_llm_engine or llm_engine
        self._intent_enabled = intent_enabled
        self.shell = shell
        self.three_layer_memory = three_layer_memory
        self.max_iterations = max_iterations
        self._tool_timeout = float(tool_timeout or 0)
        self.session_id = session_id
        self.flash_mode = flash_mode
        self._stream_partial_text = ""
        self._turn_images: List[str] = []
        self._pending_images: List[str] = []
        self._retained_images: List[str] = []
        self._image_anchors: List[Tuple[str, str]] = []
        self._retained_session: Optional[str] = None
        self._status_enabled = bool(publish_runtime_status)
        self._checkpoint_state: Dict[str, Dict[str, float]] = {}

        # 事件总线
        self._bus = event_bus_instance or event_bus
        self._event_publisher = LoopEventPublisher(self._bus)

        # Hybrid 控制器（Plan-Execute-Observe-RePlan）
        self._hybrid_controller: Optional[HybridController] = None
        self._last_hybrid_phase: str = ""  # 跟踪上一次发送的 phase
        if enable_hybrid:
            self._hybrid_controller = create_hybrid_controller(
                max_plan_steps=5,
                max_replans=3,
            )
            logger.info("[AgentLoop] Hybrid 控制器已启用（Plan→Execute→Observe→RePlan）")

        # 加载记忆配置（必须在创建 MemoryManager 之前）
        memory_dir = getattr(three_layer_memory, 'memory_dir', 'memory') if three_layer_memory else 'memory'
        self._load_memory_config(memory_dir)

        # 创建 MemoryManager（使用配置参数）
        short_term_config = self._mem_config.get("short_term", {})
        self.memory = memory or MemoryManager(
            max_history=short_term_config.get("max_history", 50),
        )

        # 启发式模块
        self.heuristics = AgentLoopIntegration() if enable_heuristics else None

        # Learning 模块（依赖 heuristics）
        self.learning = None
        if enable_learning and self.heuristics:
            learning_cfg = self._get_learning_config()
            decay = learning_cfg.get("decay", {})
            prior = learning_cfg.get("prior", {})
            self.learning = LearningIntegration(
                heuristic_engine=self.heuristics.engine,
                memory_path=learning_cfg.get("memory_path"),
                enabled=learning_cfg.get("enabled", True),
                decay_interval=decay.get("interval", 50),
                decay_factor=decay.get("factor", 0.99),
                prior_alpha=prior.get("alpha", 2.0),
                prior_beta=prior.get("beta", 2.0),
            )
            override = learning_cfg.get("override_policy")
            if override:
                self.learning.set_override_policy(override)

        # Control Loop Harness（flash_mode=False 时启用完整控制环）
        self.control_loop: Optional[ControlLoop] = None
        self._constraint_renderer: Optional[HardConstraintRenderer] = None
        self._loop_state: Optional[LoopState] = None
        self._gene_post_session_analyzer = None  # Mechanism B 分析器
        if not flash_mode and self.heuristics:
            # flash_mode=False → ControlLoop + Heuristics（完整能力）
            from app.agent.control import create_control_loop
            from app.agent.control.gene_post_session import GenePostSessionAnalyzer
            from app.core.util.runtime_paths import resolve_dir_writable
            bandit_memory_path = os.path.join(resolve_dir_writable("data"), "control", "bandit_stats.json")
            self.control_loop = create_control_loop(memory_path=bandit_memory_path)
            heuristic_thresholds = self.heuristics.config.thresholds if self.heuristics else {}
            self._constraint_renderer = HardConstraintRenderer(max_output_tokens=100, thresholds=heuristic_thresholds)
            self._gene_post_session_analyzer = GenePostSessionAnalyzer()
            logger.info("[AgentLoop] 控制环已启用（强约束模式）")
        elif flash_mode:
            # flash_mode=True → 只用 Heuristics（轻量模式）
            logger.info("[AgentLoop] 控制环已禁用")

        # 分层协作：Learning → ControlLoop
        if self.control_loop and self.learning:
            self.learning.set_control_loop(self.control_loop)
            logger.info("[AgentLoop] Learning 与 ControlLoop 已建立协作")

        # 初始化 TaskSignalMatcher（Gene 记忆系统连接）
        if three_layer_memory and three_layer_memory.repository:
            from app.agent.control.hard_constraints import TaskSignalMatcher
            TaskSignalMatcher.initialize(three_layer_memory.repository)
            logger.info("[AgentLoop] TaskSignalMatcher 已连接记忆系统")

        # 提示词构建
        shell_cwd = getattr(self.shell, '_cwd', None) if self.shell else None
        self._prompt_builder = create_default_builder(
            memory_dir=memory_dir,
            memory=self.three_layer_memory,
            shell_cwd=shell_cwd,
        )
        self._prompt_diff_tracker = PromptDiffTracker()

        # 会话笔记压缩
        session_config = self._mem_config.get("session_compact", {})
        self._notes_dir = session_config.get("notes_dir", f"{memory_dir}/notes")
        self._session_notes_cache: Dict[str, SessionNotes] = {}  # session_id -> SessionNotes
        self._session_compactor = SessionCompactor(
            llm_engine=self.llm,
            token_threshold=session_config.get("token_threshold") or None,
            compact_ratio=session_config.get("compact_ratio", 0.8),
            keep_recent_tokens=session_config.get("keep_recent_tokens", 15000),
            max_notes_length=session_config.get("max_notes_length", 0),
            repository=three_layer_memory.repository if three_layer_memory else None,
            archive=three_layer_memory.archive if three_layer_memory else None,
            session_id=self.session_id,
        )
        self._compact_enabled = bool(session_config.get("enabled", True))
        self._compact_hint_pending = False
        self._compact_tool_misses = 0
        self._last_context_tokens = 0

        # 循环控制器
        self._loop_controller = LoopController(
            max_iterations=max_iterations,
            loop_detection_threshold=loop_detection_threshold,
        )

        # 工具注册表
        self._builtin_tools: Dict[str, Any] = tools or {}
        self.tools = dict(self._builtin_tools)

        self._tool_executor = ToolExecutor(self.tools, self._builtin_tools, on_tools_changed=self._on_tools_changed)
        self._cmd_handler = CommandHandler()

        self._tool_call_count_in_round = 0

        self._pending_gene_prompt = None
        self._redirect_guidance_given = False
        self._last_ctrl_signature = "" 

        # 可等待的停止事件：停止时 set()，用于在工具执行等阻塞 await 期间立即中断
        self._stop_event = None
        self._stop_event_loop = None

    def rebuild_prompt_builder(self):
        memory_dir = getattr(self.three_layer_memory, 'memory_dir', 'memory') if self.three_layer_memory else 'memory'
        shell_cwd = getattr(self.shell, '_cwd', None) if self.shell else None
        self._prompt_builder = create_default_builder(memory_dir=memory_dir, memory=self.three_layer_memory, shell_cwd=shell_cwd)
        self._prompt_diff_tracker = PromptDiffTracker()
        logger.info("[AgentLoop] 提示词构建器已重建")

    def prompt_diff_summary(self) -> str:
        try:
            return self._prompt_diff_tracker.get_cache_summary()
        except Exception:
            return ""

    def _on_tools_changed(self, new_tools: Dict[str, Any]):
        """工具列表变化时的回调（由 ToolExecutor 调用）"""
        self.tools = new_tools
        logger.debug("[AgentLoop] 工具列表已通过回调同步: %d 个工具", len(self.tools))

    def _get_session_notes(self, session_id: str) -> SessionNotes:
        """获取或创建指定 session 的笔记管理器"""
        if session_id not in self._session_notes_cache:
            self._session_notes_cache[session_id] = SessionNotes(session_id, notes_dir=self._notes_dir)
        return self._session_notes_cache[session_id]

    def _get_session_platform_context(self, session_id: str) -> Dict[str, Any]:
        try:
            from app.agent.loop.session_manager import get_session_manager
            session_mgr = get_session_manager()
            session_info = session_mgr.get(session_id)
            
            if session_info and hasattr(session_info, "platform_context"):
                return session_info.platform_context
        except Exception as e:
            logger.debug("[AgentLoop] 获取平台上下文失败: %s", e)
        return {}

    def _load_memory_config(self, memory_dir: str):

        # 默认配置
        self._mem_config = {
            "short_term": {
                "max_history": 200,
            },
            "session_compact": {
                "enabled": True,
                "token_threshold": 0,
                "compact_ratio": 0.8,
                "keep_recent_tokens": 15000,
                "max_notes_length": 0,
                "notes_dir": f"{memory_dir}/notes",
            },
        }

        try:
            from app.core.util.agent_config import get_config
            config = get_config()
            mem_config = config.get_section("memory")

            if mem_config:
                for key in ["short_term", "session_compact", "long_term"]:
                    if key in mem_config:
                        if key not in self._mem_config:
                            self._mem_config[key] = {}
                        if isinstance(mem_config[key], dict):
                            self._mem_config[key].update(mem_config[key])
                        else:
                            self._mem_config[key] = mem_config[key]
                logger.debug("[AgentLoop] 从 AgentConfig 加载记忆配置成功")
        except Exception as e:
            logger.debug("[AgentLoop] 加载记忆配置失败，使用默认值: %s", e)

        notes_dir = self._mem_config.get("session_compact", {}).get("notes_dir") or f"{memory_dir}/notes"
        if not os.path.isabs(notes_dir):
            from app.core.util.runtime_paths import resolve_dir_writable
            notes_dir = os.path.join(resolve_dir_writable(), notes_dir)
        self._mem_config.setdefault("session_compact", {})["notes_dir"] = notes_dir

    def _get_learning_config(self) -> Dict[str, Any]:
        """获取学习模块配置"""
        try:
            from app.core.util.agent_config import get_config
            config = get_config()
            result = config.get_section("learning") or {}
        except Exception as e:
            logger.debug("[AgentLoop] 加载学习配置失败: %s", e)
            result = {}

        # memory_path 若为相对路径，基于数据根解析，避免落在 CWD（pip 安装场景）
        memory_path = result.get("memory_path")
        if memory_path and not os.path.isabs(memory_path):
            from app.core.util.runtime_paths import resolve_dir_writable
            result["memory_path"] = os.path.join(resolve_dir_writable(), memory_path)
        return result

    def _sync_hybrid_state(self) -> Optional[Dict[str, Any]]:
        """
        同步 Hybrid 状态并发送状态变化事件
        
        Returns:
            如果状态发生变化，返回事件字典；否则返回 None
        """
        if not self._hybrid_controller or not self._loop_state:
            return None
        
        self._hybrid_controller.sync_to_loop_state(self._loop_state)
        
        phase_msg = self._hybrid_controller.get_phase_message()
        if phase_msg["phase"] != self._last_hybrid_phase:
            self._last_hybrid_phase = phase_msg["phase"]
            return {
                "type": "hybrid_phase",
                "phase": phase_msg["phase"],
                "icon": phase_msg["icon"],
                "message": phase_msg["message"],
                "description": phase_msg["description"],
                "detail": phase_msg.get("detail", ""),
            }
        
        return None

    def stop(self):
        """请求停止当前推理（立即生效：中断进行中的工具执行/LLM 流式）"""
        self._loop_controller.request_stop()
        ev = self._stop_event
        if ev is None or ev.is_set():
            return
        loop = self._stop_event_loop
        try:
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(ev.set)
            else:
                ev.set()
        except RuntimeError:
            pass

    def update_config(self, flash_mode: bool = None, max_iterations: int = None, enable_learning: bool = None, intent_llm=None, intent_enabled=None):
        if flash_mode is not None and flash_mode != self.flash_mode:
            self.flash_mode = flash_mode
            if flash_mode and self.control_loop:
                self.control_loop = None
                self._constraint_renderer = None
                self._loop_state = None
                self._gene_post_session_analyzer = None
                logger.info("[AgentLoop] flash_mode 已热更新为 True，控制环已禁用")
            elif not flash_mode and not self.control_loop and self.heuristics:
                from app.agent.control import create_control_loop
                from app.agent.control.gene_post_session import GenePostSessionAnalyzer
                from app.core.util.runtime_paths import resolve_dir_writable
                self.control_loop = create_control_loop(memory_path=os.path.join(resolve_dir_writable("data"), "control", "bandit_stats.json"))
                heuristic_thresholds = self.heuristics.config.thresholds if self.heuristics else {}
                self._constraint_renderer = HardConstraintRenderer(max_output_tokens=100, thresholds=heuristic_thresholds)
                self._gene_post_session_analyzer = GenePostSessionAnalyzer()
                if self.learning:
                    self.learning.set_control_loop(self.control_loop)
                logger.info("[AgentLoop] flash_mode 已热更新为 False，控制环已启用")
            else:
                logger.info(f"[AgentLoop] flash_mode 已热更新为 {flash_mode}")
        if max_iterations is not None:
            self.max_iterations = max_iterations
            logger.info(f"[AgentLoop] max_iterations 已热更新为 {max_iterations}")
        if enable_learning is not None:
            if enable_learning and not self.learning and self.heuristics:
                learning_cfg = self._get_learning_config()
                decay = learning_cfg.get("decay", {})
                prior = learning_cfg.get("prior", {})
                self.learning = LearningIntegration(
                    heuristic_engine=self.heuristics.engine,
                    memory_path=learning_cfg.get("memory_path"),
                    enabled=learning_cfg.get("enabled", True),
                    decay_interval=decay.get("interval", 50),
                    decay_factor=decay.get("factor", 0.99),
                    prior_alpha=prior.get("alpha", 2.0),
                    prior_beta=prior.get("beta", 2.0),
                )
                override = learning_cfg.get("override_policy")
                if override:
                    self.learning.set_override_policy(override)
                if self.control_loop:
                    self.learning.set_control_loop(self.control_loop)
                logger.info("[AgentLoop] Learning 模块已热启用")
            elif not enable_learning and self.learning:
                self.learning = None
                logger.info("[AgentLoop] Learning 模块已热禁用")
        if intent_llm is not None:
            self._intent_llm = intent_llm
            logger.info("[AgentLoop] 意图 LLM 已热更新")
        if intent_enabled is not None:
            self._intent_enabled = intent_enabled
            logger.info("[AgentLoop] 意图感知 %s", "已启用" if intent_enabled else "已禁用")

    def update_tools(self, builtin_tools: Dict[str, Any] = None):
        if builtin_tools is not None:
            self._builtin_tools = dict(builtin_tools)
        self._refresh_tools()

    def _should_update_goal(self, new_input: str, current_goal: str) -> bool:
        """
        判断是否应该更新用户目标

        Args:
            new_input: 新的用户输入
            current_goal: 当前的目标

        Returns:
            是否应该更新目标
        """
        if not current_goal:
            return True

        # 检测明确的"新任务"信号词（中英文）
        new_task_keywords = [
            # 中文
            "新任务", "新的任务", "换一个", "接下来", "现在请",
            "帮我", "请帮我", "我想要", "我想让", "现在需要",
            "重新开始", "从新开始", "开始新的", "另一个问题",
            "换个话题", "换个主题", "不再", "不用了", "算了",
            # 英文
            "new task", "new question", "next task", "another one",
            "help me", "please help", "i want", "i need", "let's do",
            "start over", "restart", "different topic", "change topic",
            "never mind", "forget it", "actually", "instead",
        ]
        
        new_input_lower = new_input.lower()
        for kw in new_task_keywords:
            if kw in new_input_lower:
                if not self._is_similar_goal(new_input, current_goal):
                    return True

        # 检测明确的取消/否定当前任务（中英文）
        cancel_keywords = [
            # 中文
            "不对", "不是这个", "弄错了", "取消", "停止", "不要了",
            # 英文
            "wrong", "not this", "mistake", "cancel", "stop", "never mind",
            "don't", "dont", "nope", "incorrect",
        ]
        for kw in cancel_keywords:
            if kw in new_input_lower:
                return True

        return False

    def _is_similar_goal(self, new_input: str, current_goal: str) -> bool:

        new_words = set(new_input.lower().split())
        goal_words = set(current_goal.lower().split())
        
        stop_words = {
            # 中文
            "的", "了", "是", "在", "有", "和", "与", "或", "我", "你", "他", "她", "它",
            # 英文
            "the", "a", "an", "is", "are", "was", "were", "be", "been",
            "i", "you", "he", "she", "it", "we", "they", "me", "him", "her",
            "my", "your", "his", "her", "its", "our", "their",
            "to", "for", "of", "with", "at", "by", "from", "in", "on",
            "and", "or", "but", "so", "if", "then", "that", "this", "these",
            "please", "can", "could", "would", "will", "should", "do", "does",
        }
        new_words -= stop_words
        goal_words -= stop_words
        
        if not new_words or not goal_words:
            return False
        
        # 计算重叠率
        overlap = len(new_words & goal_words)
        similarity = overlap / min(len(new_words), len(goal_words))
        
        return similarity > 0.3  # 30% 以上重叠认为是相似目标

    @property
    def has_long_term_memory(self) -> bool:
        return self.three_layer_memory is not None

    def register_tool(self, name: str, tool_instance):
        """注册工具"""
        self.tools[name] = tool_instance
        self._builtin_tools[name] = tool_instance
        self._tool_executor.refresh_tools(self.tools)

    def _refresh_tools(self):
        """刷新工具表"""
        try:
            registry = get_component_tool_registry()
            component_tools = registry.get_component_tools()
            self.tools = {**component_tools, **self._builtin_tools}
            self._tool_executor.refresh_tools(self.tools)
            if component_tools:
                logger.info(
                    "[AgentLoop] 工具刷新 | 内置=%d | 组件工具=%d | 总计=%d",
                    len(self._builtin_tools), len(component_tools), len(self.tools),
                )
        except Exception as e:
            logger.warning("[AgentLoop] 工具刷新失败，使用内置工具: %s", e)
            self.tools = dict(self._builtin_tools)

    async def run(self, user_input: str, memory: MemoryManager = None, session_id: str = None,
                  mode: str = None) -> Dict[str, Any]:
        result = {"type": "error", "content": "", "iterations": 0, "tool_traces": []}
        async for event in self.run_stream(user_input, memory=memory, session_id=session_id, mode=mode):
            if event["type"] == "done":
                result = event
            elif event["type"] in {"stopped", "control_loop_stop", "heuristic_stop"}:
                result = {
                    **result,
                    **event,
                    "content": event.get("content", result.get("content", "")),
                    "iterations": event.get("iteration", result.get("iterations", 0)),
                    "tool_traces": event.get("tool_traces", result.get("tool_traces", [])),
                }
            elif event["type"] == "error":
                raise Exception(event.get("error", "AgentLoop stream error"))
        return result

    def save_agent_created_gene(self, agent_response: str) -> bool:
        """保存 Agent 创建的 Gene"""
        from app.agent.control.hard_constraints import GeneEvolution
        
        gene_data = GeneEvolution.parse_agent_gene_response(agent_response)
        if gene_data:
            success = GeneEvolution.save_agent_created_gene(gene_data)
            if success:
                logger.info("[AgentLoop] Agent 创建的 Gene 已保存 | task_type=%s", gene_data.get("task_type"))
            return success
        return False

    async def _llm_match_gene(self, user_input: str) -> Optional[Dict[str, Any]]:
        """用 LLM 判断用户输入是否匹配已有 Gene"""
        if not self._intent_enabled:
            return None
        from app.agent.control.constraint_gene import TaskSignalMatcher

        TaskSignalMatcher._load_from_repository()
        if not TaskSignalMatcher._cache and not TaskSignalMatcher.TASK_PATTERNS:
            return None

        gene_list = []
        for task_type, config in TaskSignalMatcher.TASK_PATTERNS.items():
            signals = ", ".join(config["signals"][:5])
            gene_list.append(f"- {task_type}: 触发词={signals}")

        for task_type, config in TaskSignalMatcher._cache.items():
            signals = ", ".join(config.get("signals", [])[:5])
            gene_list.append(f"- {task_type}: 触发词={signals}")

        prompt = f"""判断用户意图是否匹配已有任务策略，只返回匹配的策略名或 none。

可用策略：
{chr(10).join(gene_list)}

用户输入：{user_input[:200]}

匹配的策略名（或 none）："""

        try:
            resp = await self._intent_llm.chat(messages=[
                {"role": "system", "content": "你是一个意图分类器。只输出策略名或 none。"},
                {"role": "user", "content": prompt},
            ], max_tokens=10)
            result = (resp.content or "").strip().lower()
        except Exception as e:
            logger.warning("[AgentLoop] LLM Gene 匹配失败: %s", e)
            return None

        if result and result != "none":
            for task_type, config in {**TaskSignalMatcher.TASK_PATTERNS, **TaskSignalMatcher._cache}.items():
                if task_type.lower() == result:
                    logger.info("[AgentLoop] LLM Gene 匹配成功 | task_type=%s", task_type)
                    if TaskSignalMatcher._repository:
                        TaskSignalMatcher._repository.increment_usage(f"gene:{task_type}")
                    return {
                        "task_type": task_type,
                        "gene_template": config.get("gene_template", ""),
                        "forbidden_tools": config.get("forbidden_tools", []),
                        "preferred_tools": config.get("preferred_tools", []),
                    }

        logger.debug("[AgentLoop] LLM Gene 未匹配 | input=%s", user_input[:50])
        return None

    def _intent_is_dedicated(self) -> bool:
        """意图识别是否配置了独立模型"""
        return bool(
            self._intent_enabled
            and self._intent_llm is not None
            and self._intent_llm is not self.llm
        )

    def _apply_gene_declaration(self, content: str) -> None:
        if not content or not self._loop_state or self._loop_state.matched_gene_type:
            return
        import re
        match = re.search(r"\[GENE:\s*([^\]]{1,60})\]", content, re.I)
        if not match:
            return
        name = match.group(1).strip()
        try:
            from app.agent.control.constraint_gene import TaskSignalMatcher
            merged = {**TaskSignalMatcher.TASK_PATTERNS, **TaskSignalMatcher._cache}
        except Exception:
            return
        for task_type, config in merged.items():
            if task_type.lower() != name.lower():
                continue
            self._loop_state.matched_gene_type = task_type
            self._loop_state.matched_gene_content = (config or {}).get("gene_template", "")
            try:
                if TaskSignalMatcher._repository:
                    TaskSignalMatcher._repository.increment_usage(f"gene:{task_type}")
            except Exception:
                pass
            logger.info("[AgentLoop] Gene 由主模型声明 | task_type=%s", task_type)
            return

    def _get_last_assistant_message(self, memory: MemoryManager, skip_thinking: bool = True) -> str:
        for msg in reversed(memory.get_messages()):
            if msg.get("role") == "assistant" and msg.get("content"):
                content = msg.get("content", "")
                if skip_thinking and self._is_thinking_json(content):
                    continue
                return content
        return ""

    def _is_thinking_json(self, content: str) -> bool:
        if not content:
            return False
        
        content = content.strip()
        
        if content.startswith("{") and content.endswith("}"):
            try:
                data = json.loads(content)
                if isinstance(data, dict) and "reasoning" in data and "action" in data:
                    return True
            except:
                pass

        if content.startswith("```json") or content.startswith("```"):
            try:
                json_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', content, re.DOTALL)
                if json_match:
                    data = json.loads(json_match.group(1))
                    if isinstance(data, dict) and "reasoning" in data and "action" in data:
                        return True
            except:
                pass
        
        return False

    def _extract_text_from_thinking(self, content: str) -> tuple:
        """
        从内容中提取思考块和纯文本回复

        支持:
        - <think>...</think> 标签
        - ```json {reasoning, action}``` JSON 思考块
        - {reasoning: ..., action: ...} 内联 JSON

        Returns:
            (has_thinking, reasoning_text, visible_text)
            - has_thinking: 是否找到思考块
            - reasoning_text: 思考内容
            - visible_text: 纯文本回复（含思考块前后的文本）
        """
        if not content:
            return False, "", ""

        # 1. <think>...</think> 标签 — 仅剥离标签，不走 thinking 事件（交给 engine 的 reasoning_content 处理）
        think_pat = re.compile(r'<think>\s*.*?\s*</think>', re.DOTALL)
        cleaned = think_pat.sub('', content).strip()
        if cleaned != content.strip():
            return False, "", cleaned

        # 2. ```json {reasoning, action}``` 块
        json_pattern = re.compile(r'```json\s*([\s\S]*?)\s*```', re.IGNORECASE)
        match = json_pattern.search(content)

        if match:
            json_str = match.group(1).strip()
            try:
                data = json.loads(json_str)
                if isinstance(data, dict) and isinstance(data.get("reasoning"), str) and data["reasoning"].strip():
                    reasoning = data.get("reasoning", "")
                    before_json = content[:match.start()].strip()
                    after_json = content[match.end():].strip()
                    combined = f"{before_json}\n{after_json}" if before_json and after_json else (before_json or after_json)
                    return True, reasoning, combined
            except json.JSONDecodeError:
                pass

        # 3. 内联 JSON {reasoning, action}
        brace_start = content.find('{')
        if brace_start != -1:
            depth = 0
            for i in range(brace_start, len(content)):
                if content[i] == '{':
                    depth += 1
                elif content[i] == '}':
                    depth -= 1
                    if depth == 0:
                        json_str = content[brace_start:i + 1]
                        try:
                            data = json.loads(json_str)
                            if isinstance(data, dict) and isinstance(data.get("reasoning"), str) and data["reasoning"].strip():
                                before = content[:brace_start].strip()
                                after = content[i + 1:].strip()
                                combined = f"{before}\n{after}" if before and after else (before or after)
                                return True, data.get("reasoning", ""), combined
                        except json.JSONDecodeError:
                            pass
                        break

        content = content.strip()
        if content.startswith("{") and content.endswith("}"):
            try:
                data = json.loads(content)
                if isinstance(data, dict) and isinstance(data.get("reasoning"), str) and data["reasoning"].strip():
                    reasoning = data.get("reasoning", "")
                    return True, reasoning, ""
            except json.JSONDecodeError:
                pass

        return False, "", content

    def _resolve_token_budget(self) -> int:
        llm = getattr(self, "llm", None)
        cw = (
            getattr(llm, "effective_context_window", 0)
            or getattr(llm, "context_window", 0)
            or 0
        )
        try:
            cw = int(cw)
        except (TypeError, ValueError):
            cw = 0
        return cw if cw > 0 else 1000000

    def _compact_token_threshold(self) -> int:
        try:
            return int(self._session_compactor.compact_threshold())
        except Exception:
            return 0

    def _sync_context_pressure(self) -> None:
        if not self._loop_state:
            return
        self._loop_state.token_budget = self._resolve_token_budget()
        self._loop_state.context_tokens = int(getattr(self, "_last_context_tokens", 0) or 0)
        self._loop_state.compact_token_threshold = self._compact_token_threshold()

    def _resolve_runtime_max_tokens(self, constraint: Any) -> Optional[int]:
        """将控制约束映射为真正的 LLM 输出限制"""
        if not constraint:
            return None
        trigger_reason = getattr(constraint, "trigger_reason", "") or ""
        max_tokens = int(getattr(constraint, "max_tokens", 0) or 0)
        if trigger_reason.startswith("compress") and max_tokens > 0:
            return max_tokens
        return None

    def _get_forbidden_tool_names(self, constraint: Any) -> set:
        """提取本轮真正需要在运行时阻止的工具名"""
        if not constraint:
            return set()
        return {
            item for item in getattr(constraint, "forbidden", [])
            if isinstance(item, str) and item in self.tools
        }

    READ_ONLY_TOOLS = {"file", "memory", "web_search", "web_fetch", "read_file", "file_read", "shell", "shell_task", "shell_session"}
    WRITE_TOOLS = {"write_to_file", "file_write", "mkdir", "delete", "edit", "move", "copy"}

    def _can_parallel(self, tool_name: str) -> bool:
        """判断工具是否可以并行执行"""
        return tool_name in self.READ_ONLY_TOOLS

    async def _execute_tools_parallel(
        self,
        tool_calls_info: List[Dict[str, Any]],
        effective_session: str,
        iteration: int,
        effective_memory: MemoryManager,
    ):
        """顺序执行所有工具（async generator，逐个yield结果）"""
        if not tool_calls_info:
            return

        async def execute_and_yield(info: Dict[str, Any]) -> Dict[str, Any]:
            trace = await self._execute_single_tool(info, effective_session, iteration, effective_memory)
            call_id = getattr(info["tool_call"], 'id', None) or info.get("tool_call_id") or f"{info['tool_name']}_{id(info['tool_call'])}"
            return info["tool_name"], info["arguments"], trace, call_id

        for idx, info in enumerate(tool_calls_info):
            # 工具执行前检查停止：停止后不再执行剩余工具，返回已执行的痕迹
            if self._loop_controller.is_stop_requested:
                logger.info("[AgentLoop] 停止请求，跳过剩余工具执行 | 已执行 %d/%d", idx, len(tool_calls_info))
                return
            name, arguments, trace, call_id = await execute_and_yield(info)
            yield {"type": "tool_result", "tool": name, "call_id": call_id,
                   "arguments": arguments, "result": trace["result"], "duration_ms": trace["duration_ms"]}

    async def _execute_single_tool(
        self,
        info: Dict[str, Any],
        effective_session: str,
        iteration: int,
        effective_memory: MemoryManager,
    ) -> Dict[str, Any]:
        """执行单个工具并发布事件"""
        tool_call = info["tool_call"]
        tool_name = info["tool_name"]
        arguments = info["arguments"]
        tool_call_id = info["tool_call_id"]
        blocked_by_constraint = info["blocked_by_constraint"]

        t0 = time.time()
        if blocked_by_constraint:
            duration_ms = 0
            result = {
                "error": f"Tool '{tool_name}' is blocked by current control decision",
                "blocked": True,
                "reason": "redirect",
                "forbidden_tools": [],
            }
            logger.warning("[AgentLoop] 阻止重复工具调用 | tool=%s", tool_name)
            self._event_publisher.publish_tool_call_error(
                session_id=effective_session,
                iteration=iteration,
                tool_name=tool_name,
                call_id=tool_call_id,
                error=result["error"],
            )
        else:
            try:
                platform_context = self._get_session_platform_context(effective_session)
                result = await self._execute_tool_cancellable(
                    tool_call,
                    session_id=effective_session,
                    platform_context=platform_context,
                )
                if isinstance(result, dict) and result.get("_image_refs"):
                    refs = result.pop("_image_refs") or []
                    if not self._vision_can_send():
                        result = {"success": False, "error": "当前模型不支持图片输入，无法查看图片"}
                    else:
                        self._pending_images.extend(str(p) for p in refs if p)
                duration_ms = (time.time() - t0) * 1000
                if result.get("_stopped_by_user"):
                    logger.info("[AgentLoop] 工具被用户停止中断 | tool=%s", tool_name)
                    # 停止中断：不发布 tool_call_end，直接返回停止标记
                    if tool_call_id:
                        effective_memory.add_tool_result(tool_call_id, {"_stopped": True, "error": "stopped_by_user"})
                    return {
                        "tool": tool_name,
                        "arguments": arguments,
                        "result": {"_stopped": True, "error": "stopped_by_user"},
                        "duration_ms": 0,
                        "success": False,
                    }
                self._event_publisher.publish_tool_call_end(
                    session_id=effective_session,
                    iteration=iteration,
                    tool_name=tool_name,
                    call_id=tool_call_id,
                    result=result,
                    duration_ms=duration_ms,
                )
            except Exception as e:
                duration_ms = (time.time() - t0) * 1000
                result = {"error": str(e)}
                self._event_publisher.publish_tool_call_error(
                    session_id=effective_session,
                    iteration=iteration,
                    tool_name=tool_name,
                    call_id=tool_call_id,
                    error=str(e),
                )

        if isinstance(result, dict):
            result["elapsed_ms"] = round(duration_ms)
        if tool_call_id:
            effective_memory.add_tool_result(tool_call_id, result)
        self._tool_executor.track_result(tool_name, result)

        trace = {
            "tool": tool_name,
            "arguments": arguments,
            "result": result if isinstance(result, dict) else {"output": str(result)},
            "duration_ms": round(duration_ms),
            "success": not isinstance(result, dict) or (
                result.get("success") is not False and result.get("error") is None
            ),
        }

        logger.info("[AgentLoop] 发送 tool_result 事件 | tool=%s | duration=%dms", tool_name, round(duration_ms))
        return trace

    async def _execute_tool_cancellable(
        self,
        tool_call,
        session_id: str = None,
        platform_context: Dict = None,
    ) -> Dict:

        # 执行前已停止：直接返回
        if self._loop_controller.is_stop_requested or (self._stop_event and self._stop_event.is_set()):
            return {"_stopped_by_user": True, "error": "stopped_by_user"}

        _run_mode = getattr(self, "_run_mode", "run")
        if _run_mode in ("plan", "delegate"):
            from app.core.security.run_mode import mode_block_reason
            name = getattr(tool_call, "name", "") or (
                tool_call.get("name", "") if isinstance(tool_call, dict) else ""
            )
            args = getattr(tool_call, "arguments", None) if not isinstance(tool_call, dict) \
                else tool_call.get("arguments")
            reason = mode_block_reason(name, args, _run_mode)
            if reason:
                logger.warning("[AgentLoop] %s 模式拦截工具 | tool=%s", _run_mode, name)
                return {
                    "success": False, "error": reason,
                    "blocked": True, "_tool_blocked": True,
                    "plan_mode": _run_mode == "plan",
                    "delegate_mode": _run_mode == "delegate",
                }

        stop_event = self._stop_event
        if stop_event is None:
            # 未进入 run_stream（直接执行工具）：就地创建停止事件，保证可被停止
            stop_event = asyncio.Event()
            self._stop_event_loop = asyncio.get_running_loop()
            self._stop_event = stop_event

        result_box = {}
        thread_ref = {}
        loop = asyncio.get_running_loop()
        completion = loop.create_future()

        def _set_done():
            if not completion.done():
                completion.set_result(True)

        def _run_tool_in_thread():
            """在专用线程中同步执行工具，记录线程 ident 供强制中断"""
            thread_ref["ident"] = threading.get_ident()
            try:
                result_box["result"] = self._tool_executor.execute_sync(
                    tool_call,
                    session_id=session_id,
                    platform_context=platform_context,
                )
            except KeyboardInterrupt:
                # 强制中断：标记为被用户停止
                result_box["error"] = KeyboardInterrupt()
            except BaseException as e:
                result_box["error"] = e
            finally:
                result_box["done"] = True
                try:
                    loop.call_soon_threadsafe(_set_done)
                except RuntimeError:
                    pass

        thread = threading.Thread(target=_run_tool_in_thread, daemon=True, name="tool-exec")
        thread.start()

        stop_task = asyncio.create_task(stop_event.wait())
        _timeout = self._tool_timeout if self._tool_timeout > 0 else None
        try:
            done, _ = await asyncio.wait(
                {completion, stop_task}, timeout=_timeout, return_when=asyncio.FIRST_COMPLETED,
            )
            if completion not in done:
                stopped = (stop_task in done) or self._loop_controller.is_stop_requested
                tid = thread_ref.get("ident")
                if tid and not result_box.get("done"):
                    self._kill_shell_subprocesses(tid)
                    self._force_interrupt_thread(tid)
                    for _ in range(10):
                        if not thread.is_alive():
                            break
                        await asyncio.sleep(0.1)
                        if thread.is_alive() and tid:
                            self._kill_shell_subprocesses(tid)
                            self._force_interrupt_thread(tid)
                if stopped or result_box.get("done"):
                    return {"_stopped_by_user": True, "error": "stopped_by_user"}
                tool_name = getattr(tool_call, "name", "") or (tool_call.get("name", "") if isinstance(tool_call, dict) else "")
                logger.warning("[AgentLoop] 工具执行超时 | tool=%s | timeout=%ss", tool_name, self._tool_timeout)
                return {"success": False, "timeout": True, "error": f"工具执行超时（{self._tool_timeout:g} 秒）"}
        finally:
            if not stop_task.done():
                stop_task.cancel()
                try:
                    await stop_task
                except (asyncio.CancelledError, Exception):
                    pass

        if "error" in result_box:
            exc = result_box["error"]
            if isinstance(exc, KeyboardInterrupt):
                return {"_stopped_by_user": True, "error": "stopped_by_user"}
            return {"error": f"{type(exc).__name__}: {exc}"}
        return result_box.get("result", {"error": "tool returned no result"})

    def _kill_shell_subprocesses(self, thread_id: int) -> int:
        candidates = [self.shell]
        # 从工具注册表找 ShellTool
        tool_shells = getattr(self, "_tool_executor", None)
        if tool_shells is not None:
            for tool in getattr(tool_shells, "tools", {}).values():
                inner = getattr(tool, "shell", None)
                if inner is not None and inner not in candidates:
                    candidates.append(inner)
        for cand in candidates:
            try:
                if cand is not None and hasattr(cand, "kill_thread_processes"):
                    killed = cand.kill_thread_processes(thread_id)
                    if killed:
                        return killed
            except Exception:
                continue
        return 0

    @staticmethod
    def _force_interrupt_thread(thread_id: int) -> bool:

        try:
            import ctypes
            res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
                ctypes.c_long(thread_id),
                ctypes.py_object(KeyboardInterrupt),
            )
            if res == 0 or res > 1:
                # 无效线程 ID 或多个异常被设置，清理
                ctypes.pythonapi.PyThreadState_SetAsyncExc(
                    ctypes.c_long(thread_id), None
                )
                return False
            return res == 1
        except Exception:
            return False

    def _finalize_session(
        self,
        *,
        user_input: str,
        effective_session: str,
        effective_memory: MemoryManager,
        tool_traces: List[Dict[str, Any]],
        iteration: int,
        start_time: float,
        final_content: str = "",
        reason: str = "complete",
        completed: bool = True,
        cleanup_incomplete: bool = False,
        error: bool = False,
    ) -> Dict[str, Any]:
        """
        会话收尾逻辑

        Args:
            user_input: 用户原始输入
            effective_session: 会话ID
            effective_memory: 记忆管理器
            tool_traces: 工具调用轨迹
            iteration: 当前迭代次数
            start_time: 开始时间
            final_content: 最终回复内容
            reason: 结束原因
            completed: 是否正常完成
            cleanup_incomplete: 是否清理不完整的 tool_calls
            error: 是否发生错误

        Returns:
            done event dict
        """
        total_time = (time.time() - start_time) * 1000

        # 发布完成事件
        self._event_publisher.publish_response_complete(
            session_id=effective_session,
            iteration=iteration,
            content=final_content,
            total_time_ms=total_time,
        )
        self._event_publisher.publish_loop_end(
            session_id=effective_session,
            total_iterations=iteration,
            reason=reason,
            result={"type": "response", "content": final_content, "iterations": iteration},
        )

        # 持久化对话（始终在循环结束后存储完整内容）
        if cleanup_incomplete:
            self._cleanup_incomplete_tool_calls(effective_memory)
        content_to_persist = final_content or self._get_last_assistant_message(effective_memory)
        self._persist_conversation(user_input, content_to_persist, effective_session, memory=effective_memory)

        # Control Loop: 会话结束
        if self.control_loop and self._loop_state:
            self.control_loop.end_session(self._loop_state)

        # Learning: 会话结束
        if self.learning:
            stuck_iters = self._loop_state.features.stuck_iterations if self._loop_state and self._loop_state.features else 0
            self.learning.end_session(
                error=error,
                iteration=max(iteration, 1),
                max_iterations=self.max_iterations,
                tool_call_count=len([t for t in tool_traces if t.get("tool")]),
                stuck_iterations=stuck_iters,
            )

        tracked_turn_id = self._tracked_turn_id(effective_session, effective_memory)

        return {
            "type": "done",
            "content": final_content,
            "iterations": iteration,
            "tool_traces": tool_traces,
            "completed": completed,
            "total_time_ms": total_time,
            "reason": reason,
            "tracked_turn_id": tracked_turn_id,
        }

    @staticmethod
    def _tracked_turn_id(session_id, memory):
        """当前轮有文件追踪时返回 turn_id（撤回入口用）"""
        try:
            turn_id = None
            for msg in reversed(memory.messages):
                if msg.get("role") == "user" and msg.get("id") and not msg.get("_is_compacted_notes"):
                    turn_id = msg["id"]
                    break
            if turn_id:
                from app.core.util.undo_store import get_undo_store
                if get_undo_store().has_tracking(session_id, turn_id):
                    return turn_id
        except Exception:
            pass
        return None

    async def _emit_stop_and_finalize(
        self,
        *,
        stop_event: Dict[str, Any],
        user_input: str,
        effective_session: str,
        effective_memory: MemoryManager,
        tool_traces: List[Dict[str, Any]],
        iteration: int,
        start_time: float,
        final_response_content: Optional[str] = None,
    ):
        """处理 stop 场景：先发送 stop_event，再执行收尾"""
        # 让 stopped 事件也带上 turn_id，WebUI 才能标出可撤回
        if "tracked_turn_id" not in stop_event:
            stop_event = dict(stop_event)
            stop_event["tracked_turn_id"] = self._tracked_turn_id(
                effective_session, effective_memory
            )
        yield stop_event

        done_event = self._finalize_session(
            user_input=user_input,
            effective_session=effective_session,
            effective_memory=effective_memory,
            tool_traces=tool_traces,
            iteration=iteration,
            start_time=start_time,
            final_content=final_response_content or "",
            reason=stop_event.get("reason") or stop_event.get("type", "stopped"),
            completed=False,
            cleanup_incomplete=True,
            error=stop_event.get("reason") != "user_cancelled",
        )

        done_event["stop_reason"] = stop_event.get("reason")
        done_event["stop_type"] = stop_event.get("type")
        done_event["action"] = stop_event.get("action")

        yield done_event


    async def run_stream(self, user_input: str, memory: MemoryManager = None, session_id: str = None,
                         system_injection: str = None, mode: str = None, delegated_from: str = None,
                         attachments: List[Dict] = None):

        """流式执行 Agent 循环"""
        effective_memory = memory or self.memory
        effective_session = session_id or self.session_id
        _mem_tool = (self.tools or {}).get("memory")
        if _mem_tool is not None and hasattr(_mem_tool, "set_session_id"):
            _mem_tool.set_session_id(effective_session)
            if hasattr(_mem_tool, "set_runtime_memory"):
                _mem_tool.set_runtime_memory(effective_memory)
        start_time = time.time()

        self._turn_images = self._build_turn_images(attachments)
        self._pending_images = []
        if effective_session != self._retained_session:
            self._retained_images = []
            self._image_anchors = []
            self._retained_session = effective_session

        from app.core.security.run_mode import (
            normalize_mode, plan_injection, run_injection, delegate_injection,
            get_plan_habit, PLAN, DELEGATE,
        )
        self._run_mode = normalize_mode(mode)
        # 各模式都显式声明当前状态
        if self._run_mode == PLAN:
            _mode_text = plan_injection(get_plan_habit())
        elif self._run_mode == DELEGATE:
            _mode_text = delegate_injection()
        else:
            _mode_text = run_injection()
        system_injection = f"{system_injection}\n\n{_mode_text}" if system_injection else _mode_text

        self._stop_event_loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()

        if effective_memory:
            effective_memory.clear_ephemeral_messages()
            self._cleanup_incomplete_tool_calls(effective_memory)
            removed = effective_memory.remove_gene_system_messages()
            if removed > 0:
                logger.info(f"[AgentLoop] 已清理上次残留的 {removed} 条 Gene 相关消息")
                self._pending_gene_prompt = None

        self._redirect_guidance_given = False
        self._last_ctrl_signature = ""
        try:
            from app.agent.loop.auto_hints import get_auto_hint_manager
            get_auto_hint_manager().reset_skill_hint(effective_session)
        except Exception:
            pass

        try:
            # === 1. 消息接收事件 ===
            source_session_title = None
            if delegated_from:
                try:
                    from app.agent.loop.session_store import get_session_store
                    for meta in get_session_store().list_sessions(limit=200) or []:
                        if meta.session_id == delegated_from:
                            source_session_title = (meta.title or "").strip() or None
                            break
                except Exception:
                    pass
            self._event_publisher.publish_message_received(
                session_id=effective_session,
                message=user_input,
                source_session=delegated_from,
                source_session_title=source_session_title,
            )
            yield {
                "type": "message_received",
                "message": user_input,
                "source_session": delegated_from,
                "source_session_title": source_session_title,
            }
            user_msg_id = effective_memory.add_user_message(user_input)
            if self._turn_images and user_msg_id:
                for _img_path in self._turn_images:
                    self._image_anchors.append((user_msg_id, _img_path))
            self._checkpoint_turn(effective_memory, effective_session, user_input, force=True)
            if self._undo_context:
                self._tool_executor.set_turn_context(*self._undo_context)
            else:
                _turn_id = user_msg_id or f"turn_{int(time.time() * 1000)}"
                self._tool_executor.set_turn_context(effective_session, _turn_id)
                try:
                    from app.core.util.undo_store import get_undo_store
                    get_undo_store().begin_turn(effective_session, _turn_id)
                except Exception:
                    pass

            # === 1.5 会话目标更新 ===
            session_notes = self._get_session_notes(effective_session)
            current_goal = session_notes.get_goal()
            if self._should_update_goal(user_input, current_goal):
                logger.info("[AgentLoop] 检测到新目标，更新 | session=%s | 旧目标: %s | 新目标: %s",
                           effective_session, current_goal[:50] if current_goal else "(无)", user_input[:50])
                session_notes.load()
                session_notes.set_goal(user_input, force=True)
                session_notes.save()

            # === 2. 拦截系统命令 ===
            if self._cmd_handler.is_slash_command(user_input):
                async for evt in self._cmd_handler.process(user_input):
                    yield evt
                return

            # === 3. 循环 ===
            final_response_content = None
            tool_traces = []
            # 重置循环控制器
            self._loop_controller.start()
            self._session_compactor._pending_compact = False  # 重置压缩标记

            if self.heuristics:
                self.heuristics.start_session(effective_session)

            # Learning: 会话开始，选择 Policy
            if self.learning:
                policy_name = self.learning.start_session()
                logger.info("[Learning] 选择 Policy: %s", policy_name)

            # LoopState: 会话状态（Flash模式也需要，供Learning等模块使用）
            self._loop_state = LoopState(
                session_id=effective_session,
                max_iterations=self.max_iterations,
                user_input=user_input,
                available_tools=list(self.tools.keys()),
                token_budget=self._resolve_token_budget(),
            )

            # 重置 GenePostSession 评分状态（跨会话隔离）
            if self._gene_post_session_analyzer:
                self._gene_post_session_analyzer.reset_score()

            # Hybrid 控制器：每次输入重置 + 意图检测
            if self._hybrid_controller:
                # 复用笔记系统的目标检测逻辑
                if current_goal and self._should_update_goal(user_input, current_goal):
                    logger.info("[Hybrid] 检测到意图变化，重置计划")
                self._hybrid_controller.reset()
                self._last_hybrid_phase = ""
                logger.debug("[Hybrid] 控制器已重置")

            # Control Loop: 会话开始
            if self.control_loop:
                self.control_loop.start_session(self._loop_state)

            # Hybrid: 显示初始观察状态
            if self._hybrid_controller:
                phase_msg = self._hybrid_controller.get_phase_message()
                if phase_msg["phase"] != self._last_hybrid_phase:
                    self._last_hybrid_phase = phase_msg["phase"]
                    yield {
                        "type": "hybrid_phase",
                        "phase": phase_msg["phase"],
                        "icon": phase_msg["icon"],
                        "message": phase_msg["message"],
                        "description": phase_msg["description"],
                    }

            yield {"type": "status", "content": "正在思考..."}

            _gene_candidates = []
            # Gene 匹配统一由意图识别驱动（关键词匹配不准确，已移除）
            if (
                self._intent_enabled
                and self.control_loop
                and self._loop_state
                and not self._loop_state.matched_gene_type
            ):
                if self._intent_is_dedicated():
                    # 配了独立意图模型：单独调用成本低（max_tokens=10），且不污染主模型缓存
                    gene_match = await self._llm_match_gene(user_input)
                    if gene_match:
                        self._loop_state.matched_gene_type = gene_match["task_type"]
                        self._loop_state.matched_gene_content = gene_match["gene_template"]
                        logger.info(
                            "[AgentLoop] Gene 已通过独立意图模型匹配 | task_type=%s",
                            gene_match["task_type"],
                        )

                if not self._loop_state.matched_gene_type:
                    # 复用主模型：候选注入动态提示词层，由主模型顺带声明，保住前缀缓存
                    try:
                        from app.agent.control.constraint_gene import TaskSignalMatcher
                        _merged = {**TaskSignalMatcher.TASK_PATTERNS, **TaskSignalMatcher._cache}
                        _gene_candidates = [
                            {"task_type": k, "signals": (v or {}).get("signals", [])}
                            for k, v in _merged.items()
                        ]
                    except Exception:
                        _gene_candidates = []

            self._tool_call_count_in_round = 0
            self._tool_help_given = False
            self._empty_final_retried = False

            while True:
                # === 检查并注入补充消息（Gene 评估轮跳过，避免污染评估上下文，留给收尾前消费）===
                _in_gene_round = self._loop_state and getattr(self._loop_state, 'gene_processing_done', False)
                if not _in_gene_round:
                    try:
                        from app.server.task_manager import get_task_manager
                        task_mgr = get_task_manager()
                        supplements = task_mgr.drain_supplement_messages(effective_session)
                        _now = time.time()
                        _fresh = []
                        _stale = []
                        for _s in supplements:
                            _age = _now - float(_s.get("created_at") or _s.get("received_at") or _now)
                            if _age <= 300 or _s.get("source") == "session_agent":
                                _fresh.append(_s)
                            else:
                                _stale.append(_s)
                        if _stale:
                            logger.warning(
                                "[AgentLoop] 丢弃过期补充消息 | session=%s | dropped=%d | task_ids=%s",
                                effective_session, len(_stale),
                                [_s.get("task_id") for _s in _stale],
                            )
                        supplements = _fresh
                        for sup in supplements:
                            sup_content = sup.get("content", "")
                            if sup_content:
                                logger.info(f"[AgentLoop] 注入补充消息 | content={sup_content[:50]}...")
                                effective_memory.add_user_message(sup_content)
                                extra = self._build_turn_images(sup.get("attachments"))
                                for path in extra:
                                    if path not in self._turn_images:
                                        self._turn_images.append(path)
                                self._turn_images = self._turn_images[:self._MAX_TURN_IMAGES]
                                supplement_event = {
                                    "type": "supplement_injected",
                                    "content": sup_content,
                                    "source": sup.get("source", "unknown"),
                                    "notice": sup.get("notice"),
                                    "task_id": sup.get("task_id"),
                                }
                                logger.info(f"[AgentLoop] yield supplement_injected | content={sup_content[:30]}")
                                yield supplement_event
                    except Exception as e:
                        logger.warning(f"[AgentLoop] 注入补充消息失败: {e}")

                # === 在迭代开始前执行待处理的压缩 ===
                is_gene_processing = self._loop_state and getattr(self._loop_state, 'gene_processing_done', False)
                _pending_fallback = self._session_compactor.pending_fallback
                if _pending_fallback or (self._compact_enabled and not self.flash_mode and not is_gene_processing and self._session_compactor.has_pending_compact()):
                    logger.info("[AgentLoop] 执行待处理的会话压缩...")
                    yield {"type": "status", "content": "正在压缩会话记忆..."}
                    session_notes = self._get_session_notes(effective_session)
                    if await self._session_compactor.compact_now(effective_memory, session_notes, fallback=_pending_fallback):
                        self._compact_hint_pending = True
                    self._persist_conversation(
                        user_input="", response_content=None,
                        session_id=effective_session, memory=effective_memory,
                    )

                if self._loop_controller.is_stop_requested:
                    logger.info("[AgentLoop] 检测到停止请求，中断推理")
                    async for event in self._emit_stop_and_finalize(
                        stop_event={"type": "stopped", "reason": "user_cancelled", "iteration": self._loop_controller.iteration},
                        user_input=user_input,
                        effective_session=effective_session,
                        effective_memory=effective_memory,
                        tool_traces=tool_traces,
                        iteration=self._loop_controller.iteration,
                        start_time=start_time,
                        final_response_content=self._get_last_assistant_message(effective_memory),
                    ):
                        yield event
                    return

                if self._loop_controller.iteration >= self.max_iterations:
                    logger.info("[AgentLoop] 达到最大迭代硬上限 | iter=%d", self._loop_controller.iteration)
                    async for event in self._emit_stop_and_finalize(
                        stop_event={"type": "stopped", "reason": "max_iterations_exceeded", "iteration": self._loop_controller.iteration},
                        user_input=user_input,
                        effective_session=effective_session,
                        effective_memory=effective_memory,
                        tool_traces=tool_traces,
                        iteration=self._loop_controller.iteration,
                        start_time=start_time,
                        final_response_content=self._get_last_assistant_message(effective_memory),
                    ):
                        yield event
                    return

                self._loop_controller.advance()
                iteration = self._loop_controller.iteration


                _pending_guidance_msg = None
                _force_stop = False
                _active_constraint = None
                _pending_system_injection = system_injection

                # 注入当前任务的 Gene 约束（任务级运行时状态，动态注入）
                if self._loop_state and self._loop_state.matched_gene_content:
                    gene_injection = f"[任务约束 - {self._loop_state.matched_gene_type}]\n{self._loop_state.matched_gene_content}"
                    if _pending_system_injection:
                        _pending_system_injection = f"{_pending_system_injection}\n\n{gene_injection}"
                    else:
                        _pending_system_injection = gene_injection

                if self.control_loop and self._loop_state:
                    # 更新状态
                    self._loop_state.iteration = iteration
                    self._loop_state.tool_traces = tool_traces
                    last_trace = tool_traces[-1] if tool_traces else None
                    self._loop_state.last_tool_result = last_trace.get("result") if isinstance(last_trace, dict) else None
                    self._loop_state.elapsed_ms = int((time.time() - start_time) * 1000)
                    self._sync_context_pressure()

                    # 获取决策
                    decision = self.control_loop.step(self._loop_state)

                    # 更新运行时状态（供 Agent 自我感知）
                    self._publish_runtime_state()

                    # 渲染决策为强约束（三段结构）
                    constraint = self._constraint_renderer.render(
                        decision,
                        features=self._loop_state.features,
                        state=self._loop_state,
                    )
                    _active_constraint = constraint
                    ctrl_injection = self._constraint_renderer.render_combined(constraint)
                    # 控制环约束：内容变化时写入历史（去重），避免每轮重复注入
                    if ctrl_injection and ctrl_injection != self._last_ctrl_signature:
                        effective_memory.add_system_message(ctrl_injection)
                        self._last_ctrl_signature = ctrl_injection
                        logger.debug("[AgentLoop] 控制环约束已写入历史 | action=%s | iter=%d", decision.action_type, iteration)
                    _force_stop = constraint.force_stop

                    if decision.force_memory_compact and self._compact_enabled and not self.flash_mode and not is_gene_processing:
                        logger.info("[AgentLoop] 执行控制环触发的强制压缩 | iter=%d | action=%s", iteration, decision.action_type)
                        yield {"type": "status", "content": "正在根据控制决策压缩上下文..."}
                        session_notes = self._get_session_notes(effective_session)
                        if await self._session_compactor.compact_now(effective_memory, session_notes):
                            self._compact_hint_pending = True

                    if decision.should_stop or _force_stop:
                        logger.info("[ControlLoop] 终止迭代 | action=%s | trigger=%s", decision.action_type, constraint.trigger_reason)
                        async for event in self._emit_stop_and_finalize(
                            stop_event={
                                "type": "control_loop_stop",
                                "reason": constraint.trigger_reason,
                                "iteration": iteration,
                                "action": decision.action_type,
                            },
                            user_input=user_input,
                            effective_session=effective_session,
                            effective_memory=effective_memory,
                            tool_traces=tool_traces,
                            iteration=iteration,
                            start_time=start_time,
                            final_response_content=self._get_last_assistant_message(effective_memory),
                        ):
                            yield event
                        return

                if self.heuristics:
                    token_usage_dict = None
                    if self._loop_state:
                        self._sync_context_pressure()
                        token_usage_dict = {"total": self._loop_state.tokens_used}
                    context = self.heuristics.build_context(
                        session_id=effective_session,
                        iteration=iteration,
                        max_iterations=self.max_iterations,
                        tool_traces=tool_traces,
                        user_input=user_input,
                        token_usage=token_usage_dict,
                        elapsed_ms=int((time.time() - start_time) * 1000),
                        token_budget=self._resolve_token_budget(),
                        context_tokens=int(getattr(self, "_last_context_tokens", 0) or 0),
                        compact_token_threshold=self._compact_token_threshold(),
                    )

                    features_from_control = self._loop_state.features if self.control_loop else None

                    if not self.control_loop:
                        should_stop, stop_reason = self.heuristics.should_stop(context)
                        if should_stop:
                            logger.info("[Heuristics] 终止迭代 | reason=%s", stop_reason)
                            async for event in self._emit_stop_and_finalize(
                                stop_event={
                                    "type": "heuristic_stop",
                                    "reason": stop_reason,
                                    "iteration": iteration,
                                },
                                user_input=user_input,
                                effective_session=effective_session,
                                effective_memory=effective_memory,
                                tool_traces=tool_traces,
                                iteration=iteration,
                                start_time=start_time,
                                final_response_content=self._get_last_assistant_message(effective_memory),
                            ):
                                yield event
                            return

                    if not _pending_guidance_msg and not self._redirect_guidance_given:
                        redirect_guidance = self.heuristics.get_redirect_guidance(context, features_from_control)
                        if redirect_guidance:
                            suggestions = redirect_guidance.get("suggestions", [])
                            reasons = redirect_guidance.get("reasons", [])
                            tool_recommendations = self.heuristics.get_tool_recommendations(
                                context, available_tools=list(self.tools.keys()), top_k=3,
                                features=features_from_control,
                            )
                            _pending_guidance_msg = AutoHintManager.build_redirect_message(
                                reasons, suggestions, tool_recommendations
                            )
                            self._redirect_guidance_given = True
                            yield {
                                "type": "heuristic_redirect",
                                "reasons": reasons,
                                "suggestions": suggestions,
                                "iteration": iteration,
                            }

                    warnings = self.heuristics.get_warnings(context, features_from_control)
                    if warnings:
                        logger.warning("[Heuristics] %s", "; ".join(warnings))

                # Gene 创建任务写入历史一次（避免每轮重复注入）
                if self._pending_gene_prompt:
                    gene_context = f"[Gene 创建任务]\n{self._pending_gene_prompt}"
                    effective_memory.add_system_message(gene_context)
                    self._pending_gene_prompt = None
                    logger.debug("[AgentLoop] Gene 创建任务已写入历史 | iter=%d", iteration)

                # === 构建提示词 ===
                # 不裁剪历史：压缩（SessionCompactor）才是对话的"新开始"。
                # 每轮裁剪会破坏前缀缓存，且压缩阈值(100k token)会先于 API 上限触发。
                session_messages = effective_memory.get_messages()

                # 准备 REPLAN 上下文
                replan_message = None
                if (self._hybrid_controller and 
                    self._hybrid_controller.state.phase == HybridPhase.REPLAN):
                    replan_context = self._hybrid_controller.get_context_for_replan()
                    executed = replan_context.get("executed_steps", [])
                    remaining = replan_context.get("remaining_plan", [])
                    
                    replan_info = []
                    replan_info.append("=" * 40)
                    replan_info.append("[重新规划上下文]")
                    
                    if executed:
                        replan_info.append(f"\n已执行步骤 ({len(executed)}步):")
                        for i, step in enumerate(executed, 1):
                            status = "✓" if step.get("success") else "✗"
                            replan_info.append(f"  {i}. [{status}] {step.get('tool', 'unknown')} - {step.get('purpose', '')}")
                            if step.get("result_preview"):
                                preview = step.get("result_preview", "")[:100]
                                replan_info.append(f"     结果: {preview}...")
                    
                    if remaining:
                        replan_info.append(f"\n剩余计划 ({len(remaining)}步):")
                        for i, step in enumerate(remaining, 1):
                            replan_info.append(f"  {i}. {step.get('tool', 'unknown')} - {step.get('purpose', '')}")
                    
                    last_obs = replan_context.get("last_observation")
                    if last_obs and last_obs.get("reason"):
                        replan_info.append(f"\n重新规划原因: {last_obs['reason']}")
                    
                    replan_info.append("=" * 40)
                    replan_info.append("请基于以上上下文，调整剩余步骤或制定新计划。")
                    
                    replan_message = "\n".join(replan_info)

                # 构建通用 context（不注入运行时状态和计划摘要，避免干扰 LLM 判断）
                _compact_hint = self._take_compact_hint()
                if _compact_hint:
                    _pending_system_injection = (
                        f"{_pending_system_injection}\n\n{_compact_hint}"
                        if _pending_system_injection else _compact_hint
                    )
                context = {
                    "_is_first_round": iteration == 1,
                    "_flash_mode": self.flash_mode,
                    "session_messages": session_messages,
                    "user_input": user_input,
                    "system_injection": _pending_system_injection,
                    "guidance_message": _pending_guidance_msg,
                    "iteration": iteration,
                    "session_id": effective_session,
                    "tools": self.tools,
                    "tool_traces": tool_traces,
                    "gene_candidates": (
                        _gene_candidates
                        if iteration == 1
                        and not (self._loop_state and self._loop_state.matched_gene_type)
                        else []
                    ),
                }

                if iteration == 1:
                    # 第一轮：检索长期记忆（非 flash_mode）
                    if not self.flash_mode and self.three_layer_memory:
                        try:
                            mem_results = self.three_layer_memory.retrieve_context(
                                user_input, top_k=3,
                                exclude_schema_types=["control_gene"],
                            )
                            if mem_results:
                                context["long_term_results"] = \
                                    self.three_layer_memory.format_retrieved_context(mem_results)
                        except Exception as e:
                            logger.warning("[AgentLoop] 长期记忆检索失败: %s", e)

                # 通过 PromptBuilder 构建结构化消息列表
                llm_messages = self._prompt_builder.build(context)

                # REPLAN 阶段：追加动态上下文
                if replan_message:
                    llm_messages.append({
                        "role": "user",
                        "content": replan_message,
                    })
                    logger.debug("[AgentLoop] 已追加 REPLAN 上下文消息")

                # 获取工具定义
                tool_defs = self._get_tools_definition()
                logger.info("[AgentLoop] 迭代 %d: 准备调用 LLM (消息数=%d, tools=%d)",
                           iteration, len(llm_messages), len(tool_defs))

                _tokens = self._session_compactor.token_usage(
                    effective_memory, current_messages=llm_messages,
                    tools_count=len(tool_defs), tools=tool_defs,
                )
                self._last_context_tokens = int(_tokens or 0)
                _over_window = self._session_compactor.is_over_window_tokens(_tokens)
                _need_compact = _over_window or (
                    self._compact_enabled
                    and not self.flash_mode
                    and not is_gene_processing
                    and self._session_compactor.should_compact_tokens(_tokens)
                )
                if _need_compact:
                    if _over_window or self._compact_tool_misses >= 2:
                        # 兜底：超窗口，或模型连续两轮未调用 memory.compact
                        logger.info("[AgentLoop] 上下文压缩兜底")
                        yield {"type": "status", "content": "正在压缩会话记忆..."}
                        session_notes = self._get_session_notes(effective_session)
                        _compacted = await self._session_compactor.compact_now(
                            effective_memory, session_notes, fallback=_over_window,
                            cache_prefix=llm_messages, tools=tool_defs,
                        )
                        if _compacted:
                            context["session_messages"] = effective_memory.get_messages()
                            self._compact_hint_pending = True
                            _hint = self._take_compact_hint()
                            if _hint:
                                _prev = context.get("system_injection")
                                context["system_injection"] = f"{_prev}\n\n{_hint}" if _prev else _hint
                        self._compact_tool_misses = 0
                        llm_messages = self._prompt_builder.build(context)
                        self._persist_conversation(
                            user_input="", response_content=None,
                            session_id=effective_session, memory=effective_memory,
                        )
                    else:
                        # 优先让主模型自己调 memory.compact，用自己写的摘要替换历史
                        self._compact_tool_misses += 1
                        _compact_hint = (
                            "[上下文压缩] 上下文约 %d / %d tokens，请先调用 memory.compact "
                            "压缩历史（summary + goal/actions/findings/errors/pending），"
                            "压缩后再继续任务。"
                        ) % (
                            _tokens,
                            self._session_compactor.compact_threshold(),
                        )
                        _prev = context.get("system_injection") or ""
                        if _prev:
                            _prev = "\n\n".join(
                                p for p in _prev.split("\n\n")
                                if "[上下文压缩]" not in p
                            )
                        context["system_injection"] = f"{_prev}\n\n{_compact_hint}" if _prev else _compact_hint
                        llm_messages = self._prompt_builder.build(context)
                llm_messages = self._apply_vision_parts(llm_messages)
                # 经 PromptDiffTracker 流式调用 LLM（自动追踪前缀缓存 + 逐 chunk 输出）
                _stream_reasoning = []
                _stream_reasoning_start = None
                _stream_reasoning_end = None
                _stream_content = []
                _gene_filter = _GeneTagFilter()
                self._stream_partial_text = ""
                _stream_tool_calls = []
                _stream_checked = 0
                _stream_tail = ""
                response = None
                # 用辅助任务包装流式调用：主循环等待队列并检查停止标志，
                _stream_finished = asyncio.Event()
                _stream_error = None
                _stream_queue = asyncio.Queue()

                async def _collect_stream():
                    nonlocal response, _stream_error
                    try:
                        from app.agent.llm.providers.opencode import gateway_session
                        gateway_session.bind(self.session_id)
                    except Exception:
                        pass
                    try:
                        async for chunk in self._prompt_diff_tracker.chat_stream(
                            llm_engine=self.llm,
                            messages=llm_messages,
                            tools=tool_defs,
                            max_tokens=self._resolve_runtime_max_tokens(_active_constraint),
                        ):
                            _stream_queue.put_nowait(chunk)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        has_images = bool(self._turn_images or self._retained_images)
                        if has_images and self._vision_mode() == "auto" and self._is_vision_error(e):
                            from app.agent.llm.vision_capability import mark_unsupported
                            mark_unsupported(getattr(self.llm, "model", ""))
                            self._turn_images = []
                            self._retained_images = []
                            self._image_anchors = []
                            logger.warning("[AgentLoop] 模型不支持图片输入，回退为纯文本重试 | error=%s", e)
                            try:
                                async for chunk in self._prompt_diff_tracker.chat_stream(
                                    llm_engine=self.llm,
                                    messages=self._strip_vision_parts(llm_messages),
                                    tools=tool_defs,
                                    max_tokens=self._resolve_runtime_max_tokens(_active_constraint),
                                ):
                                    _stream_queue.put_nowait(chunk)
                                if effective_memory is not None:
                                    effective_memory.add_ephemeral_message(
                                        "system",
                                        "当前模型不支持图片输入，已回退为文本；只能依据文件名/描述回答，不要声称看到了图片。",
                                    )
                                return
                            except Exception as retry_err:
                                _stream_error = retry_err
                                return
                        _stream_error = e
                    finally:
                        _stream_finished.set()

                _stream_task = asyncio.create_task(_collect_stream())
                _stop_emitted = False

                try:
                    while True:
                        if self._loop_controller.is_stop_requested:
                            if not _stop_emitted:
                                _stop_emitted = True
                                _stream_task.cancel()
                                try:
                                    await _stream_task
                                except (asyncio.CancelledError, Exception):
                                    pass
                                async for event in self._emit_stop_and_finalize(
                                    stop_event={"type": "stopped", "reason": "user_cancelled", "iteration": iteration},
                                    user_input=user_input,
                                    effective_session=effective_session,
                                    effective_memory=effective_memory,
                                    tool_traces=tool_traces,
                                    iteration=iteration,
                                    start_time=start_time,
                                    final_response_content=self._get_last_assistant_message(effective_memory),
                                ):
                                    yield event
                            return
                        # 阻塞等待新 chunk，期间可被超时打断以周期性检查停止请求
                        try:
                            chunk = await asyncio.wait_for(
                                _stream_queue.get(), timeout=0.1
                            )
                        except asyncio.TimeoutError:
                            # 流已结束且队列空：退出（无 chunk 残留的异常/完成场景）
                            if _stream_finished.is_set() and _stream_queue.empty():
                                _tail = _gene_filter.flush()
                                if _tail:
                                    yield {"type": "content_chunk", "content": _tail}
                                break
                            continue
                        ctype = chunk.get("type")
                        if ctype == "content":
                            _text = chunk.get("text", "")
                            _stream_content.append(_text)
                            self._stream_partial_text = "".join(_stream_content)
                            _visible = _gene_filter.feed(_text)
                            if _visible:
                                yield {"type": "content_chunk", "content": _visible}
                            _stream_checked += len(_text)
                            _stream_tail = (_stream_tail + _text)[-4000:]
                            if _stream_checked >= 300:
                                _stream_checked = 0
                                _repeated = detect_stream_loop(_stream_tail)
                                if _repeated:
                                    logger.warning(
                                        "[AgentLoop] 检测到流式输出刷屏重复，提前终止 | repeated=%r",
                                        _repeated[:60],
                                    )
                                    _stop_emitted = True
                                    _stream_task.cancel()
                                    try:
                                        await _stream_task
                                    except (asyncio.CancelledError, Exception):
                                        pass
                                    async for event in self._emit_stop_and_finalize(
                                        stop_event={
                                            "type": "stopped",
                                            "reason": "loop_detected",
                                            "iteration": iteration,
                                        },
                                        user_input=user_input,
                                        effective_session=effective_session,
                                        effective_memory=effective_memory,
                                        tool_traces=tool_traces,
                                        iteration=iteration,
                                        start_time=start_time,
                                        # 刷屏内容不落库，避免污染记忆
                                        final_response_content="",
                                    ):
                                        yield event
                                    return
                        elif ctype == "reasoning":
                            if _stream_reasoning_start is None:
                                _stream_reasoning_start = chunk.get("start_time") or time.time()
                            _stream_reasoning_end = time.time()
                            _stream_reasoning.append(chunk.get("text", ""))
                            yield {"type": "reasoning", "content": chunk.get("text", ""), "start_time": _stream_reasoning_start}
                        elif ctype == "tool_call_start":
                            _pending_name = chunk.get("name", "")
                            try:
                                _pending_desc = ToolDescriptionGenerator.generate(
                                    _pending_name, {}
                                ).strip().rstrip("：:")
                            except Exception:
                                _pending_desc = ""
                            yield {
                                "type": "tool_call_pending",
                                "tool": _pending_name,
                                "call_id": chunk.get("id", ""),
                                "index": chunk.get("index", 0),
                                "description": _pending_desc,
                                "gene": bool(
                                    self._loop_state
                                    and getattr(self._loop_state, "gene_processing_done", False)
                                ),
                            }
                        elif ctype == "tool_calls":
                            _stream_tool_calls = chunk.get("calls", [])
                        elif ctype == "done":
                            response = chunk.get("response")
                        if self._loop_controller.is_stop_requested:
                            if not _stop_emitted:
                                _stop_emitted = True
                                _stream_task.cancel()
                                try:
                                    await _stream_task
                                except (asyncio.CancelledError, Exception):
                                    pass
                                async for event in self._emit_stop_and_finalize(
                                    stop_event={"type": "stopped", "reason": "user_cancelled", "iteration": iteration},
                                    user_input=user_input,
                                    effective_session=effective_session,
                                    effective_memory=effective_memory,
                                    tool_traces=tool_traces,
                                    iteration=iteration,
                                    start_time=start_time,
                                    final_response_content=self._get_last_assistant_message(effective_memory),
                                ):
                                    yield event
                            return
                        if _stream_finished.is_set() and _stream_queue.empty():
                            _tail = _gene_filter.flush()
                            if _tail:
                                yield {"type": "content_chunk", "content": _tail}
                            break
                    # 流式结束后清空队列残留（避免一次性 fallback 的 done 未被消费）
                    try:
                        while True:
                            chunk = _stream_queue.get_nowait()
                            ctype = chunk.get("type")
                            if ctype == "content":
                                _raw = chunk.get("text", "")
                                _stream_content.append(_raw)
                                self._stream_partial_text = "".join(_stream_content)
                                _visible = _gene_filter.feed(_raw)
                                if _visible:
                                    yield {"type": "content_chunk", "content": _visible}
                            elif ctype == "reasoning":
                                if _stream_reasoning_start is None:
                                    _stream_reasoning_start = chunk.get("start_time") or time.time()
                                _stream_reasoning_end = time.time()
                                _stream_reasoning.append(chunk.get("text", ""))
                                yield {"type": "reasoning", "content": chunk.get("text", ""), "start_time": _stream_reasoning_start}
                            elif ctype == "tool_calls":
                                _stream_tool_calls = chunk.get("calls", [])
                            elif ctype == "done":
                                response = chunk.get("response")
                    except asyncio.QueueEmpty:
                        pass
                    if _stream_error is not None:
                        raise _stream_error
                finally:
                    if not _stream_finished.is_set() and not _stream_task.done():
                        _stream_task.cancel()
                        try:
                            await _stream_task
                        except (asyncio.CancelledError, Exception):
                            pass

                if response is None:
                    from app.agent.llm.models import ChatResponse
                    response = ChatResponse(
                        content="".join(_stream_content),
                        tool_calls=_stream_tool_calls,
                        reasoning_content="".join(_stream_reasoning) or None,
                        finish_reason="stop",
                    )

                if getattr(response, "interrupted", False):
                    logger.warning("[AgentLoop] LLM 流式响应中断，已保留部分内容 | iteration=%d", iteration)
                    yield {"type": "status", "content": "网络中断，已保留已生成内容"}

                logger.info("[AgentLoop] 迭代 %d: LLM 返回 (tool_calls=%d, content长度=%d)",
                           iteration, len(response.tool_calls) if response.tool_calls else 0, len(response.content or ""))

                if response.content:
                    self._apply_gene_declaration(response.content)
                    _cleaned = strip_gene_tag(response.content)
                    if _cleaned != response.content:
                        response.content = _cleaned

                # === Hybrid: 解析思考 ===
                parsed_thought: Optional[ParsedThought] = None
                if self._hybrid_controller and response.content:
                    parsed_thought = self._hybrid_controller.process_thought(response.content)
                    logger.info(
                        "[AgentLoop] 思考解析 | action=%s | plan_steps=%d | confidence=%.2f | phase=%s",
                        parsed_thought.action.value,
                        len(parsed_thought.plan),
                        parsed_thought.confidence,
                        self._hybrid_controller.state.phase.value,
                    )
                    
                    if parsed_thought.action in (ActionType.DIRECT_RESPONSE, ActionType.CLARIFY):
                        if parsed_thought.action == ActionType.DIRECT_RESPONSE:
                            logger.info("[AgentLoop] 模型判断可直接回答，跳过工具调用")
                        else:
                            logger.info("[AgentLoop] 模型需要用户澄清")
                        effective_memory.add_assistant_message(
                            response.content or "",
                            reasoning_content=response.reasoning_content
                        )

                        # 同步 Hybrid 状态并发送事件
                        hybrid_event = self._sync_hybrid_state()
                        if hybrid_event:
                            yield hybrid_event

                        # 执行 ControlLoop 决策（flash_mode 下跳过）
                        if self._loop_state and self.control_loop:
                            self._sync_context_pressure()
                            decision = self.control_loop.step(self._loop_state)
                            if decision.should_stop:
                                logger.info("[AgentLoop] ControlLoop 决定终止循环")

                        # 统一收尾（用剥离 JSON 思考后的纯文本作为最终内容）
                        _, _, _clean_after = self._extract_text_from_thinking(response.content or "")
                        content = _clean_after or response.content or ""
                        done_event = self._finalize_session(
                            user_input=user_input,
                            effective_session=effective_session,
                            effective_memory=effective_memory,
                            tool_traces=tool_traces,
                            iteration=iteration,
                            start_time=start_time,
                            final_content=content or response.content,
                            reason="direct_response" if parsed_thought.action == ActionType.DIRECT_RESPONSE else "clarify",
                        )
                        yield done_event
                        return

                # 同步 Hybrid 状态到 LoopState（让 ControlLoop 感知）
                hybrid_event = self._sync_hybrid_state()
                if hybrid_event:
                    yield hybrid_event

                # 记录 LLM 输出内容（用于检测重复循环）
                if self._loop_state and response.content:
                    self._loop_state.recent_llm_outputs.append(response.content)
                    # 保留最近 10 条
                    if len(self._loop_state.recent_llm_outputs) > 10:
                        self._loop_state.recent_llm_outputs.pop(0)

                # 更新 token 统计
                # tokens_used = latest_prompt + 累计 completion
                if response.usage and self._loop_state:
                    prompt_tokens = response.usage.get("prompt_tokens", 0)
                    completion_tokens = response.usage.get("completion_tokens", 0)
                    self._loop_state.last_prompt_tokens = prompt_tokens
                    self._loop_state.total_completion_tokens += completion_tokens
                    self._loop_state.tokens_used = prompt_tokens + self._loop_state.total_completion_tokens
                    logger.debug(
                        "[AgentLoop] Token 统计 | prompt=%d | completion=%d | 累计prompt(最新)=%d | 累计completion=%d | total=%d",
                        prompt_tokens, completion_tokens,
                        self._loop_state.last_prompt_tokens,
                        self._loop_state.total_completion_tokens,
                        self._loop_state.tokens_used
                    )

                self._publish_runtime_state()

                self._event_publisher.publish_loop_iteration(
                    session_id=effective_session,
                    iteration=iteration,
                    max_iterations=self.max_iterations,
                    has_tool_calls=bool(response.tool_calls),
                )

                # === 5. 输出截断检测（提前到工具执行前，防止截断的 tool_calls 带残缺参数被执行） ===
                if hasattr(response, 'finish_reason') and response.finish_reason == "length":
                    logger.info("[AgentLoop] 输出被截断 (finish_reason=length)，继续迭代补充...")
                    if not self.flash_mode:
                        effective_memory.add_assistant_message(
                            response.content or "",
                            reasoning_content=response.reasoning_content
                        )
                    yield {"type": "status", "content": "输出被截断，正在补充..."}
                    continue

                # === 5.5 处理工具调用 ===
                if response.tool_calls:
                    self._tool_call_count_in_round += len(response.tool_calls)
                    for _tc in response.tool_calls:
                        try:
                            if _tc.name == "memory":
                                _args = _tc.arguments or {}
                                if str(_args.get("command") or "").strip() == "compact":
                                    self._compact_tool_misses = 0
                                    self._session_compactor.invalidate_token_anchor()
                        except Exception:
                            pass

                    # Gene 处理轮次：计数工具调用，限制最多 5 次
                    if self._loop_state and getattr(self._loop_state, 'gene_processing_done', False):
                        self._loop_state.gene_tool_call_count += len(response.tool_calls)
                        if self._loop_state.gene_tool_call_count > 5:
                            logger.warning("[AgentLoop] Gene 处理轮次工具调用超过 5 次，强制结束")
                            effective_memory.add_user_message(
                                "[系统提示 - Gene 创建评估] Gene 评估工具调用次数过多，请简要说明当前进展后结束。"
                            )
                            # 重置 Gene 处理标记，让正常流程结束
                            self._loop_state.gene_creation_source = ""
                            self._loop_state.gene_creation_prompt = None
                            self._loop_state.gene_processing_done = False
                            self._loop_state.gene_tool_call_count = 0

                    # LLM 在工具调用前输出的文本内容（interim content）
                    # 流式已逐 chunk 产出 content_chunk，此处仅保留文本供 memory 使用
                    interim_content = (response.content or "").strip()

                    # 收集本轮所有工具调用信息（先收集，再批量写入 memory）
                    tool_calls_info: List[Dict[str, Any]] = []
                    # Gene 处理轮次跳过控制约束阻止
                    is_gene_processing_round = self._loop_state and getattr(self._loop_state, 'gene_processing_done', False)
                    for tool_call in response.tool_calls:
                        tool_name = getattr(tool_call, 'name', '') or ''
                        arguments = getattr(tool_call, 'arguments', None) or {}
                        if not isinstance(arguments, dict):
                            arguments = {}
                        # Gene 处理轮次不阻止工具调用
                        if is_gene_processing_round:
                            blocked_by_constraint = False
                        else:
                            blocked_by_constraint = False

                        # 使用 LLM 返回的原始 tool_call.id，保持 ID 一致性
                        original_tool_call_id = getattr(tool_call, 'id', None)

                        description = ToolDescriptionGenerator.generate(tool_name, arguments)
                        desc_str = description if isinstance(description, str) else str(description)
                        logger.debug("[AgentLoop] 工具描述（兜底）: %s", desc_str[:60] if desc_str else "")

                        # 使用 tool_call.id 作为唯一标识符（确保前后端匹配）
                        call_id = original_tool_call_id or f"{tool_name}_{id(tool_call)}"
                        logger.info("[AgentLoop] 发送 tool_start 事件 | tool=%s | call_id=%s", tool_name, call_id)
                        yield {"type": "tool_start", "tool": tool_name, "arguments": arguments, "description": description, "call_id": call_id, "gene": is_gene_processing_round}

                        self._event_publisher.publish_tool_call_start(
                            session_id=effective_session,
                            iteration=iteration,
                            tool_name=tool_name,
                            arguments=arguments,
                            call_id=original_tool_call_id or call_id,
                        )

                        tool_calls_info.append({
                            "tool_call": tool_call,
                            "tool_name": tool_name,
                            "arguments": arguments,
                            "tool_call_id": original_tool_call_id,
                            "blocked_by_constraint": blocked_by_constraint,
                        })

                    if tool_calls_info:
                        tool_calls_data = [
                            {
                                "tool_name": info["tool_name"],
                                "arguments": info["arguments"],
                                "tool_call_id": info["tool_call_id"],
                            }
                            for info in tool_calls_info
                        ]
                        # 保存 tool_calls 到 memory（Flash 模式也保存）
                        content_for_memory = interim_content if interim_content else None
                        reasoning_duration_ms = 0
                        if _stream_reasoning_start and _stream_reasoning_end and response.reasoning_content:
                            reasoning_duration_ms = round((_stream_reasoning_end - _stream_reasoning_start) * 1000)
                        tool_call_ids = effective_memory.add_tool_calls_batch(
                            tool_calls_data,
                            content=content_for_memory,
                            reasoning_content=response.reasoning_content,
                            reasoning_duration_ms=reasoning_duration_ms,
                        )
                        # 更新 tool_calls_info 中的 tool_call_id 为实际写入的 ID
                        for idx, info in enumerate(tool_calls_info):
                            if idx < len(tool_call_ids):
                                info["tool_call_id"] = tool_call_ids[idx]

                    await asyncio.sleep(0.05)

                    # 收集本轮迭代的工具调用结果（append 到外层 tool_traces）
                    iteration_traces = []
                    async for event in self._execute_tools_parallel(
                        tool_calls_info, effective_session, iteration, effective_memory
                    ):
                        if not isinstance(event, dict):
                            yield event
                            continue
                        if event.get("type") == "tool_result":
                            tool_name = event.get("tool", "")
                            arguments = event.get("arguments", {})
                            result = event.get("result", {})
                            duration_ms = event.get("duration_ms", 0)
                            success = not isinstance(result, dict) or (
                                result.get("success") is not False and result.get("error") is None
                            )
                            trace_item = _slim_trace({
                                "tool": tool_name,
                                "arguments": arguments,
                                "result": result,
                                "duration_ms": duration_ms,
                                "success": success,
                            })
                            iteration_traces.append(trace_item)
                            tool_traces.append(trace_item)  # 同时添加到累积的 traces
                            _fold_old_traces(tool_traces)
                            
                            # 记录错误信息到 LoopState
                            if not success and self._loop_state:
                                error_msg = result.get("error", "") if isinstance(result, dict) else str(result)
                                if error_msg:
                                    self._loop_state.last_error = error_msg
                                    logger.debug("[AgentLoop] 记录工具错误 | tool=%s | error=%s", tool_name, error_msg[:50])
                        yield event

                    # 工具轮结束即落库：闪退/强杀最多丢当前 LLM 流（节流 + 线程池写）
                    await self._checkpoint_turn_async(effective_memory, effective_session, user_input)

                    # 工具执行后立即检查停止：停止时马上 emit 停止，不再走下一轮迭代
                    if self._loop_controller.is_stop_requested:
                        logger.info("[AgentLoop] 工具执行后检测到停止请求，立即中断")
                        async for event in self._emit_stop_and_finalize(
                            stop_event={"type": "stopped", "reason": "user_cancelled", "iteration": iteration},
                            user_input=user_input,
                            effective_session=effective_session,
                            effective_memory=effective_memory,
                            tool_traces=tool_traces,
                            iteration=iteration,
                            start_time=start_time,
                            final_response_content=self._get_last_assistant_message(effective_memory),
                        ):
                            yield event
                        return

                    if self._loop_state:
                        self._publish_runtime_state()

                    # === Hybrid: 观察执行结果 ===
                    if self._hybrid_controller and iteration_traces:
                        for trace in iteration_traces:
                            next_step = self._hybrid_controller.get_next_step()
                            if next_step:
                                obs = self._hybrid_controller.observe_result(
                                    step=next_step,
                                    success=trace.get("success", False),
                                    output=trace.get("result"),
                                )
                                logger.info(
                                    "[Hybrid] 观察(计划内) | tool=%s | success=%s | matched=%s | phase=%s",
                                    trace.get("tool"),
                                    obs.success,
                                    obs.matched_expectation,
                                    self._hybrid_controller.state.phase.value,
                                )

                                self._loop_state.last_observation_success = obs.success
                                self._loop_state.last_observation_matched = obs.matched_expectation
                                self._loop_state.last_observation_needs_replan = obs.needs_replan
                                self._loop_state.last_observation_replan_reason = obs.replan_reason
                                self._loop_state.last_observation_suggest_replan = obs.suggest_replan
                                self._loop_state.last_observation_suggestion_reason = obs.suggestion_reason
                                
                                if obs.needs_replan:
                                    logger.warning(
                                        "[Hybrid] 需要重新规划 | reason=%s",
                                        obs.replan_reason
                                    )
                                elif obs.suggest_replan:
                                    logger.info(
                                        "[Hybrid] 建议重新规划 | reason=%s | 请评估是否需要调整计划",
                                        obs.suggestion_reason
                                    )
                            else:
                                logger.debug(
                                    "[Hybrid] 观察(计划外) | tool=%s | success=%s",
                                    trace.get("tool"),
                                    trace.get("success", False),
                                )
                        
                        # 观察后同步状态
                        hybrid_event = self._sync_hybrid_state()
                        if hybrid_event:
                            yield hybrid_event

                    # Control Loop: 每轮结束，更新 Bandit
                    if self.control_loop and self._loop_state:
                        last_iter_trace = iteration_traces[-1] if iteration_traces else None
                        self._loop_state.last_tool_result = last_iter_trace.get("result") if isinstance(last_iter_trace, dict) else None
                        reward = self.control_loop.end_round(self._loop_state)
                        logger.debug("[ControlLoop] 本轮结束 | reward=%.2f | cumulative=%.2f", reward, self._loop_state.cumulative_reward)

                    # Mechanism B: 复杂任务检测（基于决策环统计）
                    # 检测高复杂度/快速恶化场景，提示 Agent 创建 Gene
                    # 注意：在 Gene 处理轮次中（gene_processing_done=True）不触发新的检测
                    is_gene_processing = getattr(self._loop_state, 'gene_processing_done', False)
                    if (self._gene_post_session_analyzer and self._loop_state 
                        and not getattr(self._loop_state, 'needs_agent_gene_creation', False)
                        and not is_gene_processing):
                        gene_prompt = self._gene_post_session_analyzer.build_agent_gene_prompt(
                            user_input=self._loop_state.user_input or "",
                            tool_traces=self._loop_state.tool_traces or [],
                            loop_state=self._loop_state,
                            total_time_ms=self._loop_state.elapsed_ms or 0,
                            final_content=response.content if response else ""
                        )
                        if gene_prompt:
                            self._loop_state.gene_creation_prompt = gene_prompt
                            self._loop_state.needs_agent_gene_creation = True
                            self._loop_state.gene_creation_source = "complexity"  # 标记为复杂任务触发（主Agent处理）
                            logger.info("[AgentLoop] Mechanism B 检测到复杂任务，将提示 Agent 查看 Gene")
                        else:
                            # 添加详细日志帮助调试
                            score = self._gene_post_session_analyzer.calculate_complexity_score(
                                self._loop_state.tool_traces or [],
                                self._loop_state,
                                self._loop_state.elapsed_ms or 0
                            )
                            delta = self._gene_post_session_analyzer.calculate_score_delta(score)
                            logger.debug(f"[AgentLoop] Mechanism B 未触发 | score={score:.2f} delta={delta:+.2f} threshold=0.70")

                    # Gene 创建：根据来源选择处理方式
                    if self._loop_state and getattr(self._loop_state, 'needs_agent_gene_creation', False):
                        user_input_for_gene = getattr(self._loop_state, 'user_input', '')
                        gene_prompt = getattr(self._loop_state, 'gene_creation_prompt', None)
                        gene_source = getattr(self._loop_state, 'gene_creation_source', '')

                        if gene_source == "complexity":
                            # 复杂任务 -> 主 Agent 在最终回复中评估是否创建 Gene（不额外发请求）
                            logger.info("[AgentLoop] Gene 创建：复杂任务触发，由主 Agent 在最终回复中处理")
                        elif gene_source == "failure":
                            # 失败累积不再后台创建 Gene（额外 LLM 请求会破坏前缀缓存）
                            logger.debug("[AgentLoop] Gene 创建：失败累积来源已禁用")

                        # 重置标记
                        self._loop_state.needs_agent_gene_creation = False

                    # Learning: 迭代级别反馈更新
                    if self.learning and self._loop_state:
                        stuck_iters = self._loop_state.features.stuck_iterations if self._loop_state.features else 0
                        tool_count = len(iteration_traces)  # 本轮工具调用数量
                        self.learning.update_round(
                            iteration=self._loop_state.iteration,
                            max_iterations=self._loop_state.max_iterations,
                            tool_call_count=tool_count,
                            stuck_iterations=stuck_iters,
                        )

                    # 检查主 Agent 回复中是否包含 Gene 创建
                    if response and response.content:
                        self.save_agent_created_gene(response.content)

                    # 会话笔记压缩（在下一次迭代开始时执行）
                    _tokens = self._session_compactor.token_usage(
                        effective_memory, current_messages=llm_messages,
                        tools_count=len(tool_defs), tools=tool_defs,
                    )
                    self._last_context_tokens = int(_tokens or 0)
                    _over_window = self._session_compactor.is_over_window_tokens(_tokens)
                    if _over_window or (self._compact_enabled and not self.flash_mode and not is_gene_processing and self._session_compactor.should_compact_tokens(_tokens)):
                        self._session_compactor.request_compact(fallback=_over_window)

                    continue

                # === 5.7 工具帮助检测 ===
                _help_keywords = ["工具帮助", "参数格式", "tool_help", "tool help",
                                  "怎么调用工具", "如何使用工具", "查看工具列表", "工具的参数是什么", "不确定参数怎么写"]
                content_preview = (response.content or "").strip()[:200]
                content_lower = content_preview.lower()
                is_help_request = (
                    not response.tool_calls
                    and not getattr(self, "_tool_help_given", False)
                    and any(kw in content_lower for kw in _help_keywords)
                    and ("?" in content_preview or "？" in content_preview or "请" in content_preview or "help" in content_lower)
                )
                if is_help_request:
                    tool_defs = self._get_tools_definition()
                    help_text = AutoHintManager.format_tool_help(tool_defs)
                    logger.info("[AgentLoop] 检测到工具帮助请求，注入工具定义")
                    self._tool_help_given = True
                    if not self.flash_mode:
                        effective_memory.add_assistant_message(
                            response.content or "",
                            reasoning_content=response.reasoning_content
                        )
                        effective_memory.add_user_message(
                            f"[系统] 以下是可用工具的完整定义，请参考后重新执行操作：\n\n{help_text}"
                        )
                    yield {"type": "status", "content": "正在分析工具定义..."}
                    continue

                # === 6. 最终回复===
                content = response.content or ""

                # 空最终回复兜底：一次性重试，避免用户收到空响应
                if not content.strip():
                    if not getattr(self, "_empty_final_retried", False) and iteration < self.max_iterations:
                        logger.warning("[AgentLoop] 最终回复为空，注入提示后重试 | iter=%d", iteration)
                        self._empty_final_retried = True
                        if not self.flash_mode:
                            effective_memory.add_assistant_message("")
                            effective_memory.add_user_message(
                                "[系统] 上一轮回复为空，请直接给出最终回答。"
                            )
                        yield {"type": "status", "content": "回复为空，正在重新生成..."}
                        continue
                    logger.warning("[AgentLoop] 最终回复为空且无法重试，终止 | iter=%d", iteration)
                    # 空回复不能算正常完成
                    async for event in self._emit_stop_and_finalize(
                        stop_event={
                            "type": "stopped",
                            "reason": "empty_response",
                            "iteration": iteration,
                        },
                        user_input=user_input,
                        effective_session=effective_session,
                        effective_memory=effective_memory,
                        tool_traces=tool_traces,
                        iteration=iteration,
                        start_time=start_time,
                        final_response_content="",
                    ):
                        yield event
                    return

                is_looping, repeated_output = self._loop_controller.check_output_loop(content)
                if is_looping:
                    logger.warning("[AgentLoop] 检测到循环重复输出")
                    # 流式已逐 chunk 产出，此处仅保存 memory
                    if not self.flash_mode:
                        effective_memory.add_assistant_message(
                            content,
                            reasoning_content=response.reasoning_content
                        )
                    async for event in self._emit_stop_and_finalize(
                        stop_event={
                            "type": "stopped",
                            "reason": "loop_detected",
                            "repeated_output": repeated_output,
                            "iteration": iteration,
                        },
                        user_input=user_input,
                        effective_session=effective_session,
                        effective_memory=effective_memory,
                        tool_traces=tool_traces,
                        iteration=iteration,
                        start_time=start_time,
                        final_response_content=content,  
                    ):
                        yield event
                    return


                content = response.content or ""
                final_response_content = content

                # Control Loop: 每轮结束（无工具调用时也要更新 Bandit）
                if self.control_loop and self._loop_state:
                    self._loop_state.last_tool_result = None
                    reward = self.control_loop.end_round(self._loop_state)
                    logger.debug("[ControlLoop] 本轮结束（无工具调用）| reward=%.2f", reward)

                # Learning: 迭代级别反馈更新
                if self.learning and self._loop_state:
                    stuck_iters = self._loop_state.features.stuck_iterations if self._loop_state.features else 0
                    self.learning.update_round(
                        iteration=self._loop_state.iteration,
                        max_iterations=self._loop_state.max_iterations,
                        tool_call_count=0,
                        stuck_iterations=stuck_iters,
                    )

                # 保存消息到 memory（Flash 模式也保存，但不注入上下文）
                reasoning_duration_ms = 0
                if _stream_reasoning_start and _stream_reasoning_end and response.reasoning_content:
                    reasoning_duration_ms = round((_stream_reasoning_end - _stream_reasoning_start) * 1000)
                effective_memory.add_assistant_message(
                    content,
                    reasoning_content=response.reasoning_content,
                    reasoning_duration_ms=reasoning_duration_ms,
                )
                # 流式已逐 chunk 产出 thinking/content_chunk，此处不再重复 yield

                # 收尾前消费补充消息（置于 Gene 提炼之前：用户消息优先，Gene 评估基于完整会话）
                # 上限轮不 drain：消息留在队列，由下一次 start_task 继承
                _tail_content = ""
                if iteration < self.max_iterations:
                    try:
                        from app.server.task_manager import get_task_manager
                        _tail_sups = get_task_manager().drain_supplement_messages(effective_session)
                        _now = time.time()
                        _tail_fresh = []
                        _tail_stale = []
                        for _s in _tail_sups:
                            _age = _now - float(_s.get("created_at") or _s.get("received_at") or _now)
                            if _age <= 300 or _s.get("source") == "session_agent":
                                _tail_fresh.append(_s)
                            else:
                                _tail_stale.append(_s)
                        if _tail_stale:
                            logger.warning(
                                "[AgentLoop] 丢弃过期补充消息 | session=%s | dropped=%d | task_ids=%s",
                                effective_session, len(_tail_stale),
                                [_s.get("task_id") for _s in _tail_stale],
                            )
                        _tail_sups = _tail_fresh
                    except Exception:
                        _tail_sups = []
                    _tail_ready = [s for s in _tail_sups if (s.get("content") or "").strip()]
                else:
                    logger.warning("[AgentLoop] 已达最大迭代，补充消息留待下次任务")
                    _tail_ready = []
                if _tail_ready:
                    _lag = max(
                        (time.time() - s.get("received_at", time.time()) for s in _tail_ready),
                        default=0.0,
                    )
                    logger.info(
                        "[AgentLoop] 最终回复后消费补充消息 | n=%d | 滞后%.1fs",
                        len(_tail_ready), _lag,
                    )
                    # Gene 评估收尾轮：先清标志，补充轮不继承 Gene 状态
                    if self._loop_state and getattr(self._loop_state, 'gene_processing_done', False):
                        self._loop_state.gene_creation_source = ""
                        self._loop_state.gene_creation_prompt = None
                        self._loop_state.gene_processing_done = False
                        self._loop_state.gene_tool_call_count = 0
                    for _s in _tail_ready:
                        _body = (_s.get("content") or "").strip()
                        if not _body:
                            continue
                        effective_memory.add_user_message(_body)
                        yield {
                            "type": "supplement_injected",
                            "content": _body,
                            "source": "pre_final_drain",
                            "notice": _s.get("notice"),
                            "task_id": _s.get("task_id"),
                        }
                    continue

                # Mechanism B: 复杂任务触发，在最终回复后由主 Agent 处理 Gene
                if self._loop_state and getattr(self._loop_state, 'gene_creation_source', '') == "complexity":
                    gene_prompt = getattr(self._loop_state, 'gene_creation_prompt', None)
                    if gene_prompt and not getattr(self._loop_state, 'gene_processing_done', False):
                        logger.info("[AgentLoop] Mechanism B: 触发 Gene 评估轮次")
                        self._pending_gene_prompt = gene_prompt
                        self._loop_state.gene_processing_done = True
                        yield {"type": "status", "content": "正在评估是否需要创建或进化 Gene..."}
                        continue
                    elif getattr(self._loop_state, 'gene_processing_done', False):
                        logger.info("[AgentLoop] Mechanism B: Gene 评估完成")
                        self._loop_state.gene_creation_source = ""
                        self._loop_state.gene_creation_prompt = None
                        self._loop_state.gene_processing_done = False
                        self._loop_state.gene_tool_call_count = 0
                        self._pending_gene_prompt = None

                # 统一收尾
                done_event = self._finalize_session(
                    user_input=user_input,
                    effective_session=effective_session,
                    effective_memory=effective_memory,
                    tool_traces=tool_traces,
                    iteration=iteration,
                    start_time=start_time,
                    final_content=final_response_content,
                    reason="complete",
                )
                yield done_event
                return

        except asyncio.CancelledError:
            try:
                self._cleanup_incomplete_tool_calls(effective_memory)
                self._persist_conversation(user_input, None, effective_session, memory=effective_memory)
            except Exception:
                pass
            raise

        except Exception as e:
            # Control Loop: 会话结束（异常）
            if self.control_loop and self._loop_state:
                self.control_loop.end_session(self._loop_state)

            # Learning: 会话结束（异常）
            if self.learning:
                current_iteration = iteration if 'iteration' in dir() else 1
                stuck_iters = self._loop_state.features.stuck_iterations if self._loop_state and self._loop_state.features else 0
                self.learning.end_session(
                    error=True,
                    iteration=current_iteration,
                    max_iterations=self.max_iterations,
                    stuck_iterations=stuck_iters,
                )

            import traceback as tb_module
            self._event_publisher.publish_error(
                session_id=effective_session if 'effective_session' in dir() else "",
                error_type=type(e).__name__,
                error_message=str(e),
                traceback=tb_module.format_exc(),
            )
            try:
                self._persist_conversation(user_input, None, effective_session, memory=effective_memory)
            except Exception:
                pass
            yield {"type": "error", "error": _describe_error(e)}

        finally:
            # 模式只作用于本轮，避免污染后续任务
            self._run_mode = "run"
            # 关闭窗口/生成器被 aclose 等不走收尾的路径，靠这里兜底落库
            self._persist_partial_stream(effective_memory)
            self._checkpoint_turn(effective_memory, effective_session, user_input, force=True)
            try:
                self._tool_executor.set_turn_context(None, None)
            except Exception:
                pass

    _MAX_TURN_IMAGES = 4
    _MAX_KEEP_IMAGES = 3

    COMPACT_RECALL_HINT = (
        "[上下文压缩提示] 更早的对话已被压缩成摘要。"
        "完成当前任务若还需要摘要里没有的细节（文件内容、报错原文、早先的工具输出等），"
        '先调用 memory.recall(query="关键词") 检索归档原文，不要凭猜测继续。'
    )

    def _take_compact_hint(self) -> str:
        """压缩后只注入一次的召回提示"""
        if not self._compact_hint_pending:
            return ""
        self._compact_hint_pending = False
        return self.COMPACT_RECALL_HINT

    def _vision_mode(self) -> str:
        mode = getattr(self.llm, "vision_mode", None)
        if mode is None:
            info = getattr(self.llm, "model_info", None)
            mode = "auto" if getattr(info, "supports_vision", False) else "off"
        return mode

    def _vision_can_send(self) -> bool:
        if self._vision_mode() == "off":
            return False
        if self._vision_mode() == "auto":
            from app.agent.llm.vision_capability import is_unsupported
            if is_unsupported(getattr(self.llm, "model", "")):
                return False
        return True

    def _keep_last_images(self) -> int:
        return self._MAX_KEEP_IMAGES

    def _build_turn_images(self, attachments) -> List[str]:
        paths = []
        seen = set()
        for att in attachments or []:
            if not isinstance(att, dict) or att.get("file_type") != "image":
                continue
            path = att.get("vision_local_path") or att.get("local_path") or ""
            if not path or path in seen or not os.path.isfile(path):
                continue
            seen.add(path)
            paths.append(path)
            if len(paths) >= self._MAX_TURN_IMAGES:
                break
        return paths

    def _image_content_parts(self, paths: List[str]):
        from app.core.util.attachment_store import image_to_part
        parts = []
        for path in paths:
            part = image_to_part(path)
            if not part:
                continue
            parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{part['mime']};base64,{part['b64']}"},
                "_filename": part["filename"],
            })
        return parts

    def _apply_vision_parts(self, messages: List[Dict]) -> List[Dict]:
        pending = list(dict.fromkeys(p for p in self._pending_images if p))
        self._pending_images = []
        keep = self._keep_last_images()
        if not self._vision_can_send():
            self._retained_images = []
            self._image_anchors = []
            return messages

        if keep:
            self._image_anchors = self._image_anchors[-keep:]
            self._retained_images = [p for _, p in self._image_anchors][-keep:]
        else:
            self._image_anchors = []
            self._retained_images = []

        by_msg: Dict[str, List[str]] = {}
        for msg_id, path in self._image_anchors:
            if msg_id and path:
                by_msg.setdefault(msg_id, []).append(path)

        anchored = False
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            msg_id = msg.get("id")
            paths = by_msg.get(msg_id) if msg_id else None
            if not paths or not isinstance(msg.get("content"), str):
                continue
            parts = self._image_content_parts(list(dict.fromkeys(paths)))
            if not parts:
                continue
            clean = [{k: v for k, v in p.items() if k != "_filename"} for p in parts]
            msg["content"] = clean + [{"type": "text", "text": msg["content"]}]
            anchored = True

        if not anchored:
            base_parts = self._image_content_parts(list(dict.fromkeys(self._turn_images)))
            if base_parts:
                parts = [{k: v for k, v in p.items() if k != "_filename"} for p in base_parts]
                for msg in reversed(messages):
                    if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                        msg["content"] = parts + [{"type": "text", "text": msg["content"]}]
                        break

        pending_parts = self._image_content_parts(pending)
        if pending_parts:
            names = "、".join(p.get("_filename", "图片") for p in pending_parts)
            content = [{"type": "text", "text": f"[图片：{names}]"}]
            content += [{k: v for k, v in p.items() if k != "_filename"} for p in pending_parts]
            messages.append({"role": "user", "content": content})

        return messages

    @staticmethod
    def _strip_vision_parts(messages: List[Dict]) -> List[Dict]:
        stripped = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                text = "\n".join(
                    p.get("text", "") for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                )
                msg = {**msg, "content": text}
            stripped.append(msg)
        return stripped

    @staticmethod
    def _is_vision_error(err: Exception) -> bool:
        text = str(err).lower()
        if not text:
            return False
        if not any(k in text for k in ("image", "vision", "multimodal")):
            return False
        return any(k in text for k in ("support", "invalid", "unsupported", "400", "content"))

    def _get_tools_definition(self) -> List[Dict]:
        """获取所有工具的 LLM 定义（只读类模式只下发允许的工具）"""
        self._refresh_tools()
        definitions = []
        for tname, tool in self.tools.items():
            if hasattr(tool, "definition"):
                definitions.append(tool.definition)
            elif hasattr(tool, "__dict__") and "definition" in tool.__dict__:
                definitions.append(tool.definition)

        from app.core.security.run_mode import blocked_tools_for_mode
        blocked = blocked_tools_for_mode(getattr(self, "_run_mode", "run"))
        if blocked:
            definitions = [
                d for d in definitions
                if (d.get("function") or {}).get("name") not in blocked
            ]

        builtin_count = len(self._builtin_tools)
        comp_count = len(definitions) - builtin_count
        tool_names = [d["function"]["name"] for d in definitions]
        logger.info(
            "[AgentLoop] 发送工具定义 | 内置=%d | 组件=%d | 总计=%d | names=%s",
            builtin_count, max(comp_count, 0), len(definitions), tool_names,
        )
        return definitions

    def _cleanup_incomplete_tool_calls(self, memory):
        """移除不完整的 tool_call（没有对应 tool_result 的），保留其他内容"""
        messages = memory.messages
        tool_call_ids = set()
        tool_result_ids = set()
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                for tc in msg.get("tool_calls", []):
                    tool_call_ids.add(tc.get("id"))
            elif msg.get("role") == "tool":
                tool_result_ids.add(msg.get("tool_call_id"))
        incomplete_ids = tool_call_ids - tool_result_ids
        if not incomplete_ids:
            return
        logger.info("[AgentLoop] 清理 %d 个不完整 tool_call", len(incomplete_ids))
        cleaned = []
        for msg in messages:
            if not isinstance(msg, dict):
                cleaned.append(msg)
                continue
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                remaining_tcs = [tc for tc in msg.get("tool_calls", []) if tc.get("id") not in incomplete_ids]
                if remaining_tcs:
                    msg = {**msg, "tool_calls": remaining_tcs}
                    cleaned.append(msg)
                elif msg.get("content"):
                    cleaned.append({**msg, "tool_calls": None})
            else:
                cleaned.append(msg)
        memory.messages = cleaned

    def _persist_conversation(self, user_input, response_content=None, session_id=None, memory=None):
        """对话结束后持久化到三层记忆系统"""
        sid = session_id or self.session_id
        if not self.has_long_term_memory:
            return
        try:
            all_messages = memory.get_messages() if memory else None
            actual_response = response_content
            
            # 如果没有传入 response_content，从 memory 中查找
            if not actual_response and all_messages:
                for msg in reversed(all_messages):
                    if msg.get("role") == "assistant" and msg.get("content"):
                        content = msg.get("content", "")
                        # 跳过纯 JSON 思考（工具调用前的 interim content）
                        if self._is_thinking_json(content):
                            continue
                        actual_response = content
                        break
            
            # 如果所有 assistant 消息都是 JSON 思考，取最后一条
            if not actual_response and all_messages:
                for msg in reversed(all_messages):
                    if msg.get("role") == "assistant" and msg.get("content"):
                        actual_response = msg.get("content", "")
                        break
            
            if not actual_response:
                actual_response = "[无回复内容]" if user_input else ""
            if not actual_response and not all_messages:
                logger.debug("[AgentLoop] 无内容可持久化，跳过")
                return

            # 增量归档：压缩基准调用（user_input=="" 且含快照）从快照起保存全部（快照仅此处归档）；
            # 普通轮次定位最后一个非快照 user 取增量，快照消息过滤
            round_messages = self._round_messages(all_messages, user_input)

            source_id = self.three_layer_memory.persist_session(
                user_input, actual_response, session_id=sid, messages=round_messages,
            )
            archive = getattr(self.three_layer_memory, "archive", None)
            if archive is not None and hasattr(archive, "flush"):
                archive.flush()

            logger.info("[AgentLoop] 对话已持久化 | session=%s | archive_id=%s", sid, source_id[:12] if source_id else "N/A")
        except Exception as mem_e:
            logger.error("[AgentLoop] 对话持久化失败: %s", mem_e)
            try:
                self._event_publisher.publish_error(
                    session_id=sid,
                    error_type="MemoryPersistError",
                    error_message=str(mem_e),
                    traceback="",
                )
            except Exception as bus_e:
                logger.warning("[AgentLoop] 发布持久化错误事件失败: %s", bus_e)

    def _publish_runtime_state(self):
        if not getattr(self, "_status_enabled", True) or self._loop_state is None:
            return
        try:
            set_runtime_status(self._loop_state)
        except Exception:
            pass

    @staticmethod
    def _round_messages(all_messages, user_input):
        """取本轮增量消息（收尾与运行中检查点共用）"""
        if not all_messages:
            return []
        compact_idx = next(
            (i for i, m in enumerate(all_messages) if m.get("_is_compacted_notes")), -1
        )
        if not user_input and compact_idx >= 0:
            return all_messages[compact_idx:]

        # 锚定本轮 user_input（补充消息 drain 后会插入更晚的 user 消息，
        # 盲取最后一条 user 会把本轮原始用户消息排除在归档外）
        last_user_idx = -1
        if user_input:
            for i in range(len(all_messages) - 1, -1, -1):
                m = all_messages[i]
                if m.get("role") == "user" and not m.get("_is_compacted_notes") and m.get("content") == user_input:
                    last_user_idx = i
                    break
        if last_user_idx < 0:
            for i in range(len(all_messages) - 1, -1, -1):
                if all_messages[i].get("role") == "user" and not all_messages[i].get("_is_compacted_notes"):
                    last_user_idx = i
                    break
        if last_user_idx >= 0:
            round_messages = all_messages[last_user_idx:]
        elif compact_idx >= 0:
            round_messages = all_messages[compact_idx + 1:]
        else:
            round_messages = all_messages
        return [m for m in round_messages if not m.get("_is_compacted_notes")]

    def _checkpoint_payload(self, memory, session_id=None, user_input="", force=False):
        """切片与节流在主线程完成，返回 (session_id, round_messages) 或 None"""
        if not self.has_long_term_memory or memory is None:
            return None
        all_messages = memory.get_messages()
        if not all_messages:
            return None
        sid = session_id or self.session_id
        state_map = getattr(self, "_checkpoint_state", None)
        if state_map is None:
            state_map = {}
            self._checkpoint_state = state_map
        state = state_map.get(sid)
        now = time.time()
        if not force and state:
            if (len(all_messages) - state["count"] < _CHECKPOINT_MIN_NEW
                    and now - state["ts"] < _CHECKPOINT_INTERVAL):
                return None
        round_messages = self._round_messages(all_messages, user_input)
        if not round_messages:
            return None
        state_map[sid] = {"count": len(all_messages), "ts": now}
        return sid, round_messages

    def _write_checkpoint(self, session_id, round_messages):
        try:
            self.three_layer_memory.archive.append_messages(
                session_id=session_id, messages=round_messages,
            )
        except Exception as e:
            logger.warning("[AgentLoop] 增量落库失败: %s", e)

    def _checkpoint_turn(self, memory, session_id=None, user_input="", force=False):
        """同步检查点：收尾/取消/生成器关闭路径必须同步执行，不能 await"""
        try:
            payload = self._checkpoint_payload(memory, session_id, user_input, force=force)
            if payload:
                self._write_checkpoint(*payload)
        except Exception as e:
            logger.warning("[AgentLoop] 增量落库失败: %s", e)

    async def _checkpoint_turn_async(self, memory, session_id=None, user_input="", force=False):
        """工具轮检查点：写库丢线程池，避免多会话并发时阻塞事件循环"""
        try:
            payload = self._checkpoint_payload(memory, session_id, user_input, force=force)
        except Exception as e:
            logger.warning("[AgentLoop] 增量落库失败: %s", e)
            return
        if payload:
            await asyncio.to_thread(self._write_checkpoint, *payload)

    def _persist_partial_stream(self, memory):
        """中断时把已展示的半截流式文本补进 memory"""
        text = getattr(self, "_stream_partial_text", "")
        self._stream_partial_text = ""
        if not text or memory is None:
            return
        try:
            for msg in memory.messages:
                if msg.get("role") == "assistant" and text in (msg.get("content") or ""):
                    return
            memory.add_assistant_message(text)
        except Exception:
            pass

    async def run_scheduler_task(
        self,
        task_info: Dict[str, Any],
        session_id: str = None,
    ) -> Dict[str, Any]:
        """
        执行定时任务（与用户对话使用相同的 AgentLoop 流程）

        Args:
            task_info: 定时任务信息
                - task_id: 任务ID
                - task_name: 任务名称
                - prompt: 任务提示词
                - triggered_at: 触发时间
                - run_count: 执行次数
            session_id: 会话ID

        Returns:
            执行结果
        """
        task_id = task_info.get("task_id", "unknown")
        task_name = task_info.get("task_name", "未命名任务")
        prompt = task_info.get("prompt", "")
        triggered_at = task_info.get("triggered_at", "")
        run_count = task_info.get("run_count", 0)

        effective_session = session_id or self.session_id

        logger.info(
            "[AgentLoop] 执行定时任务 | task_id=%s | name=%s | session=%s | run_count=%d",
            task_id, task_name, effective_session, run_count
        )

        scheduler_context = f"""[定时任务触发]
任务ID: {task_id}
任务名称: {task_name}
触发时间: {triggered_at}
执行次数: {run_count}

任务内容:
{prompt}

---
请执行上述定时任务。"""

        scheduler_task_info = {
            "task_id": task_id,
            "task_name": task_name,
            "triggered_at": triggered_at,
            "run_count": run_count,
        }

        try:
            result = {"type": "error", "content": "", "iterations": 0, "tool_traces": []}
            event_counter = 0
            first_event = True
            
            async for event in self.run_stream(scheduler_context, session_id=effective_session):
                event_counter += 1
                decorated_event = {
                    **event,
                    "event_id": event_counter,
                    "session_id": effective_session,
                    "scheduler_task": True,
                }
                
                if first_event:
                    decorated_event["scheduler_task_info"] = scheduler_task_info
                    first_event = False
                
                try:
                    from app.server.routes.ws_event_manager import ws_publish_event
                    ws_publish_event("chat_event", decorated_event, session_id=None)
                except Exception as ws_e:
                    logger.debug("[AgentLoop] WebSocket 推送失败: %s", ws_e)
                
                if event["type"] == "done":
                    result = event
                elif event["type"] in {"stopped", "control_loop_stop", "heuristic_stop"}:
                    result = {
                        **result,
                        **event,
                        "content": event.get("content", result.get("content", "")),
                        "iterations": event.get("iteration", result.get("iterations", 0)),
                        "tool_traces": event.get("tool_traces", result.get("tool_traces", [])),
                    }
                elif event["type"] == "error":
                    raise Exception(event.get("error", "AgentLoop stream error"))

            return {
                "success": True,
                "task_id": task_id,
                "task_name": task_name,
                "result": result,
                "executed_at": triggered_at,
            }

        except Exception as e:
            logger.error(
                "[AgentLoop] 定时任务执行失败 | task_id=%s | error=%s",
                task_id, str(e)
            )
            return {
                "success": False,
                "task_id": task_id,
                "task_name": task_name,
                "error": str(e),
                "executed_at": triggered_at,
            }
