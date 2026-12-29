# -*- coding: utf-8 -*-
"""TUI 自定义模型添加向导：步骤顺序、获取失败转手动、保存后回到模型列表并刷新"""
import asyncio
import unittest

from textual.app import App

from app.tui.model_picker import ModelAddScreen, ModelPickerScreen, ProviderPickerScreen
from app.tui.theme import register_cellium_themes


class _FakeApp(App):
    def tr(self, key, *args):
        return key

    def notify(self, *a, **k):
        pass

    def _current_model_name(self):
        return ""

    def _refresh_status(self):
        pass

    def _update_model_placeholder(self):
        pass

    async def _append_system(self, msg):
        pass


def _run(coro_fn):
    async def main():
        app = _FakeApp()
        register_cellium_themes(app)
        app.theme = "cellium-light"
        async with app.run_test(size=(100, 30)) as pilot:
            return await coro_fn(app, pilot)
    return asyncio.run(main())


class TestModelAddFlow(unittest.TestCase):

    def test_steps_order(self):
        keys = [s[0] for s in ModelAddScreen.STEPS]
        self.assertEqual(keys, ["name", "api_key", "base_url", "model_id", "context_window"])

    def test_base_url_triggers_fetch_and_falls_back_to_manual(self):
        async def scenario(app, pilot):
            screen = ModelAddScreen()
            await app.push_screen(screen)
            await pilot.pause()

            screen.query_one("#add-input").value = "my-model"
            screen._advance()
            self.assertEqual(screen._current_key(), "api_key")

            screen.query_one("#add-input").value = "sk-test"
            screen._advance()
            self.assertEqual(screen._current_key(), "base_url")

            screen._fetch_endpoint_models_sync = lambda: []
            screen.query_one("#add-input").value = "https://api.example.com/v1"
            screen._advance()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()
            return screen._current_key(), screen._phase

        key, phase = _run(scenario)
        self.assertEqual(key, "model_id")
        self.assertEqual(phase, "steps")

    def test_fetch_success_shows_list_and_skips_model_id_input(self):
        async def scenario(app, pilot):
            screen = ModelAddScreen()
            await app.push_screen(screen)
            await pilot.pause()

            screen._fetch_endpoint_models_sync = lambda: [
                {"id": "m-1", "name": "M1", "context_length": 128000}
            ]
            screen._values["name"] = "my-model"
            screen._values["api_key"] = "sk-test"
            screen._values["base_url"] = "https://api.example.com/v1"
            await screen._try_fetch_endpoint_models()
            await pilot.pause()
            self.assertEqual(screen._phase, "pick")

            screen._pick_endpoint_model("m-1")
            await pilot.pause()
            self.assertEqual(screen._current_key(), "context_window")
            self.assertEqual(screen._values["model_id"], "m-1")
            self.assertEqual(screen._values["context_window"], "128000")

        _run(scenario)

    def test_save_returns_to_model_picker_and_reloads(self):
        async def scenario(app, pilot):
            picker = ModelPickerScreen([], "", global_model="")
            await app.push_screen(picker)
            await pilot.pause()
            await app.push_screen(ProviderPickerScreen())
            await pilot.pause()
            screen = ModelAddScreen()
            await app.push_screen(screen)
            await pilot.pause()

            reloaded = []
            picker._reload_models = lambda: reloaded.append(True)
            screen._persist = lambda *a, **k: None

            import app.server.routes.config as cfg
            orig = cfg.reload_llm_engine

            async def _fake_reload():
                return None

            cfg.reload_llm_engine = _fake_reload
            try:
                await screen._save()
                await pilot.pause()
            finally:
                cfg.reload_llm_engine = orig
            return type(app.screen).__name__, reloaded, len(app.screen_stack)

        name, reloaded, depth = _run(scenario)
        self.assertEqual(name, "ModelPickerScreen")
        self.assertEqual(reloaded, [True])
        self.assertEqual(depth, 2)


if __name__ == "__main__":
    unittest.main()
