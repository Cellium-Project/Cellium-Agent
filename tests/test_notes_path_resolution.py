# -*- coding: utf-8 -*-
import os

import pytest

from app.agent.memory.session_notes import SessionNotes


def _patch_root(monkeypatch, tmp_path):
    import app.core.util.runtime_paths as runtime_paths

    def fake_resolve(*parts):
        base = str(tmp_path)
        if parts:
            base = os.path.join(base, *parts)
        os.makedirs(base, exist_ok=True)
        return base

    monkeypatch.setattr(runtime_paths, "resolve_dir_writable", fake_resolve)
    return fake_resolve


def test_relative_notes_dir_resolved_to_data_root(tmp_path, monkeypatch):
    _patch_root(monkeypatch, tmp_path)
    notes = SessionNotes("s1", notes_dir="memory/notes")
    assert notes.notes_dir == os.path.join(str(tmp_path), "memory", "notes")
    assert notes.notes_path.startswith(notes.notes_dir)


def test_absolute_notes_dir_kept(tmp_path, monkeypatch):
    _patch_root(monkeypatch, tmp_path)
    custom = str(tmp_path / "custom-notes")
    notes = SessionNotes("s1", notes_dir=custom)
    assert notes.notes_dir == custom


def test_empty_notes_dir_uses_memory_subdir(tmp_path, monkeypatch):
    _patch_root(monkeypatch, tmp_path)
    notes = SessionNotes("s1")
    assert notes.notes_dir == os.path.join(str(tmp_path), "memory", "notes")


def test_notes_dir_not_left_in_cwd(tmp_path, monkeypatch):
    _patch_root(monkeypatch, tmp_path)
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    notes = SessionNotes("s1", notes_dir="memory/notes")
    notes.set_pending(["a"])
    notes.save()

    assert not (workdir / "memory").exists()
    assert os.path.exists(notes.notes_path)
