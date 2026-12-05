from __future__ import annotations

import importlib.util
import os
import time
from pathlib import Path

_HOOK_PATH = Path(__file__).resolve().parents[1] / "scripts" / "precommit_npm_hook.py"
_SPEC = importlib.util.spec_from_file_location("precommit_npm_hook", _HOOK_PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
hook = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(hook)


def _write_package_files(project):
    (project / "package.json").write_text('{"scripts":{"lint":"eslint ."}}\n', encoding="utf-8")
    (project / "package-lock.json").write_text('{"lockfileVersion":3}\n', encoding="utf-8")


def test_dependencies_current_requires_marker_and_project_bin(tmp_path):
    project = tmp_path / "client"
    bin_dir = project / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    _write_package_files(project)
    (bin_dir / "eslint").write_text("#!/usr/bin/env node\n", encoding="utf-8")

    assert not hook._dependencies_current(project, ["eslint"])

    (project / "node_modules" / hook._MARKER_NAME).write_text(
        f"{hook._dependency_hash(project)}\n",
        encoding="utf-8",
    )

    assert hook._dependencies_current(project, ["eslint"])


def test_dependencies_current_rejects_stale_marker(tmp_path):
    project = tmp_path / "client"
    bin_dir = project / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    _write_package_files(project)
    (bin_dir / "eslint").write_text("#!/usr/bin/env node\n", encoding="utf-8")
    (project / "node_modules" / hook._MARKER_NAME).write_text("stale\n", encoding="utf-8")

    assert not hook._dependencies_current(project, ["eslint"])


def test_ensure_dependencies_runs_npm_ci_before_hook_script(tmp_path, monkeypatch):
    project = tmp_path / "client"
    project.mkdir()
    _write_package_files(project)
    calls: list[list[str]] = []

    def _fake_run(cmd, project_dir):
        calls.append(cmd)
        bin_dir = project / "node_modules" / ".bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "eslint").write_text("#!/usr/bin/env node\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(hook, "_npm_command", lambda: "npm")
    monkeypatch.setattr(hook, "_run", _fake_run)

    assert hook._ensure_dependencies(project, ["eslint"]) == 0
    assert calls == [["npm", "--prefix", str(project), "ci", "--no-audit", "--no-fund"]]
    assert hook._dependencies_current(project, ["eslint"])


def test_ensure_dependencies_removes_stale_node_modules_before_npm_ci(tmp_path, monkeypatch):
    project = tmp_path / "client"
    stale = project / "node_modules" / "old-package"
    stale.mkdir(parents=True)
    _write_package_files(project)

    def _fake_run(_cmd, _project_dir):
        assert not stale.exists()
        bin_dir = project / "node_modules" / ".bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "eslint").write_text("#!/usr/bin/env node\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(hook, "_npm_command", lambda: "npm")
    monkeypatch.setattr(hook, "_run", _fake_run)

    assert hook._ensure_dependencies(project, ["eslint"]) == 0


def test_npm_env_uses_short_isolated_temp_cache_on_windows(tmp_path, monkeypatch):
    project_a = tmp_path / "OPC_UA_Clients" / "Release1" / "IJT_Node_Client"
    project_b = tmp_path / "OPC_UA_Clients" / "Release2" / "IJT_Web_Client"
    project_a.mkdir(parents=True)
    project_b.mkdir(parents=True)
    short_tmp = tmp_path / "t"
    short_tmp.mkdir()

    monkeypatch.delenv("npm_config_cache", raising=False)
    monkeypatch.setattr(hook.sys, "platform", "win32")
    monkeypatch.setattr(hook.tempfile, "gettempdir", lambda: str(short_tmp))

    env_a = hook._npm_env(project_a)
    env_b = hook._npm_env(project_b)
    cache_a = Path(env_a["npm_config_cache"])
    cache_b = Path(env_b["npm_config_cache"])

    assert cache_a.parent == short_tmp / "ijt-npm-cache"
    assert cache_b.parent == short_tmp / "ijt-npm-cache"
    assert cache_a != cache_b
    assert cache_a.is_dir() and cache_b.is_dir()


def test_npm_env_uses_project_tmp_on_posix_and_respects_override(tmp_path, monkeypatch):
    project = tmp_path / "client"
    project.mkdir()

    monkeypatch.delenv("npm_config_cache", raising=False)
    monkeypatch.setattr(hook.sys, "platform", "linux")
    env = hook._npm_env(project)
    assert Path(env["npm_config_cache"]) == project / "tmp" / "precommit-npm-cache"

    custom = tmp_path / "custom-cache"
    monkeypatch.setenv("npm_config_cache", str(custom))
    env_override = hook._npm_env(project)
    cache_vals = [v for k, v in env_override.items() if k.lower() == "npm_config_cache"]
    assert cache_vals == [str(custom)]


def test_npm_env_prunes_stale_windows_caches_and_preserves_recent_and_active(tmp_path, monkeypatch):
    project = tmp_path / "OPC_UA_Clients" / "Release1" / "IJT_Node_Client"
    project.mkdir(parents=True)
    short_tmp = tmp_path / "t"
    cache_root = short_tmp / "ijt-npm-cache"
    stale_dir = cache_root / "deadbeef"
    recent_dir = cache_root / "cafebabe"
    (stale_dir / "_cacache").mkdir(parents=True)
    (stale_dir / "_cacache" / "index").write_text("old", encoding="utf-8")
    recent_dir.mkdir(parents=True)

    monkeypatch.delenv("npm_config_cache", raising=False)
    monkeypatch.setattr(hook.sys, "platform", "win32")
    monkeypatch.setattr(hook.tempfile, "gettempdir", lambda: str(short_tmp))

    active_dir = hook._npm_cache_dir(project)
    active_dir.mkdir(parents=True)

    now = time.time()
    ten_days_ago = now - (10 * 86400)
    one_day_ago = now - 86400
    os.utime(stale_dir, (ten_days_ago, ten_days_ago))
    os.utime(active_dir, (ten_days_ago, ten_days_ago))
    os.utime(recent_dir, (one_day_ago, one_day_ago))

    env = hook._npm_env(project)

    assert Path(env["npm_config_cache"]) == active_dir
    assert not stale_dir.exists()
    assert recent_dir.is_dir()
    assert active_dir.is_dir()
    assert active_dir.stat().st_mtime > ten_days_ago
