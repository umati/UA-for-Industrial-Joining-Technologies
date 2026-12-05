"""
Unit tests for _StepResult (run_all_tests.py runner infrastructure).

Guards the PASS / WARN / FAIL / SKIP state model so advisory tools
like Semgrep can never accidentally block the suite.

Key invariants tested:
  - warn=True  → shows as WARN, excluded from both passed and failed counts
  - ok=False   → shows as FAIL, counted in failed (blocks suite)
  - ok=True    → shows as PASS, counted in passed
  - skipped=True → shows as SKIP, excluded from all outcome counts
  - Semgrep parse-failure path produces warn=True (non-blocking by design)
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Import _StepResult from run_all_tests.py (the runner script, not a package)
# ---------------------------------------------------------------------------

_RUNNER_DIR = Path(__file__).parents[2]  # = IJT_Console_Client/
sys.path.insert(0, str(_RUNNER_DIR))
_mod = importlib.import_module("run_all_tests")
# Assign as Any so mypy can resolve attribute access on dynamically-imported class
_StepResult: Any = _mod._StepResult


# ---------------------------------------------------------------------------
# _StepResult state model
# ---------------------------------------------------------------------------


def test_default_state_is_fail():
    """Freshly created _StepResult defaults to FAIL (ok=False, warn=False, skipped=False)."""
    r = _StepResult("label")
    assert not r.ok
    assert not r.warn
    assert not r.skipped


def test_pass_state():
    r = _StepResult("label")
    r.ok = True
    assert r.ok
    assert not r.warn
    assert not r.skipped


def test_warn_state_is_not_ok_and_not_fail():
    """warn=True must be distinct from both ok=True (PASS) and ok=False (FAIL)."""
    r = _StepResult("label")
    r.warn = True
    assert r.warn
    assert not r.skipped


def test_skip_state():
    r = _StepResult("label")
    r.skipped = True
    r.ok = True
    assert r.skipped


def test_semgrep_https_preflight_checks_rules_endpoint(monkeypatch):
    seen: list[str] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

    class _Requests:
        @staticmethod
        def get(url: str, timeout: float):
            seen.append(url)
            assert timeout == 5.0
            return _Response()

    monkeypatch.setitem(sys.modules, "requests", _Requests)

    assert _mod._is_https_reachable("semgrep.dev")
    assert seen == ["https://semgrep.dev/c/p/default"]


def test_pypi_https_preflight_checks_json_endpoint(monkeypatch):
    seen: list[str] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

    class _Requests:
        @staticmethod
        def get(url: str, timeout: float):
            seen.append(url)
            assert timeout == 5.0
            return _Response()

    monkeypatch.setitem(sys.modules, "requests", _Requests)

    assert _mod._is_https_reachable("pypi.org")
    assert seen == ["https://pypi.org/pypi/pip/json"]


def test_pip_audit_timeout_is_advisory_skip():
    timeout_output = "[TIMEOUT] Command exceeded 30s limit: pip-audit\n"
    with (
        patch.object(_mod, "_tool_available", return_value=True),
        patch.object(_mod, "_is_https_reachable", return_value=True),
        patch.object(Path, "mkdir", return_value=None),
        patch.object(Path, "write_text", return_value=None),
        patch.object(_mod, "_run", return_value=(1, timeout_output)) as run_cmd,
    ):
        result = _mod._step_pip_audit()

    assert result.ok
    assert result.skipped
    assert "network unavailable" in result.note
    command = run_cmd.call_args.args[0]
    assert "--progress-spinner" in command
    assert "--timeout" in command
    assert "--cache-dir" in command
    assert run_cmd.call_args.kwargs["timeout_label"] == "pip-audit"


def test_run_uses_own_process_group_on_posix(monkeypatch, tmp_path):
    captured_kwargs: dict[str, Any] = {}

    class _FakeProcess:
        pid = 12345
        returncode = 0

        def __init__(self, *_args, **kwargs):
            captured_kwargs.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def communicate(self, timeout):
            assert timeout == 10
            return "ok\n", ""

    monkeypatch.setattr(_mod.sys, "platform", "linux")
    monkeypatch.setattr(_mod.subprocess, "Popen", _FakeProcess)

    rc, output = _mod._run(["python", "--version"], cwd=tmp_path, timeout=10)

    assert rc == 0
    assert output == "ok\n"
    assert captured_kwargs["start_new_session"] is True


def test_opcua_security_step_uses_configured_wall_clock_timeout(monkeypatch, tmp_path):
    calls: list[dict[str, Any]] = []

    def _fake_run(cmd, **kwargs):
        calls.append(kwargs)
        for arg in cmd:
            if isinstance(arg, str) and arg.startswith("--junitxml="):
                Path(arg.split("=", 1)[1]).write_text(
                    '<testsuites tests="1" failures="0" errors="0" skipped="0">'
                    '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="t1"/></testsuite>'
                    "</testsuites>\n",
                    encoding="utf-8",
                )
        return 0, "33 passed in 1.23s"

    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: False)
    monkeypatch.setattr(_mod, "_run", _fake_run)

    result = _mod._step_opcua_security_tests("console-client-opcua-security-windows", "windows", 40461)

    assert result.ok
    assert calls
    assert calls[0]["timeout"] == _mod._OPCUA_SECURITY_TIMEOUT_SEC
    assert calls[0]["timeout_label"] == "Console OPC UA security console-client-opcua-security-windows"


@pytest.mark.parametrize("explicit", [False, True])
def test_opcua_security_junit_path_supports_ci_and_isolated_runs(monkeypatch, tmp_path, explicit):
    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: True)
    target = "console-client-opcua-security-windows"
    requested = str(tmp_path / "ci-report.xml") if explicit else None

    def _fake_sec_run(cmd, **_kwargs):
        for arg in cmd:
            if isinstance(arg, str) and arg.startswith("--junitxml="):
                Path(arg.split("=", 1)[1]).write_text(
                    '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="t1"/></testsuite>\n',
                    encoding="utf-8",
                )
        return 0, "1 passed"

    with patch.object(_mod, "_run", side_effect=_fake_sec_run) as run_cmd:
        result = _mod._step_opcua_security_tests(target, "windows", 40477, junit_xml=requested)
    assert result.ok
    expected = requested or str(tmp_path / f"opcua-security-{target}.xml")
    assert f"--junitxml={expected}" in run_cmd.call_args.args[0]
    assert "--no-cov" not in run_cmd.call_args.args[0]
    assert run_cmd.call_args.kwargs["extra_env"]["COVERAGE_FILE"] == str(tmp_path / ".coverage-security")


def test_inside_venv_uses_prefix_not_resolved_executable(monkeypatch, tmp_path):
    """Linux venv bin/python symlinks must not trigger recursive relaunch."""
    venv = tmp_path / ".venv_test"
    venv.mkdir()
    hosted_python = tmp_path / "hostedtoolcache" / "Python" / "3.14.5" / "x64" / "bin"
    hosted_python.mkdir(parents=True)
    python = hosted_python / "python3.14"
    python.write_text("", encoding="utf-8")

    monkeypatch.setattr(_mod, "_VENV", venv)
    monkeypatch.setattr(_mod, "ensure_uv", lambda project: "managed-uv")
    monkeypatch.setattr(_mod.sys, "prefix", str(venv))
    monkeypatch.setattr(_mod.sys, "executable", str(python))

    assert _mod._inside_venv()


def test_inside_venv_rejects_other_venv(monkeypatch, tmp_path):
    project_venv = tmp_path / "project" / ".venv_test"
    other_venv = tmp_path / "other" / ".venv"
    project_venv.mkdir(parents=True)
    other_venv.mkdir(parents=True)

    monkeypatch.setattr(_mod, "_VENV", project_venv)
    monkeypatch.setattr(_mod.sys, "prefix", str(other_venv))

    assert not _mod._inside_venv()


def test_sync_environment_runs_uv_sync(monkeypatch, tmp_path):
    venv = tmp_path / ".venv_test"
    venv.mkdir()
    commands: list[list[str]] = []

    def fake_check_call(cmd, **kwargs):
        commands.append(list(cmd))

    monkeypatch.setattr(_mod, "_VENV", venv)
    monkeypatch.setattr(_mod, "ensure_uv", lambda project: "managed-uv")
    monkeypatch.setattr(_mod.subprocess, "check_call", fake_check_call)
    monkeypatch.delenv("SKIP_VENV_INSTALL", raising=False)

    _mod._sync_environment()

    assert commands
    assert commands[0][1] == "sync"
    assert "--locked" in commands[0]
    assert "--group" in commands[0]
    assert "dev" in commands[0]


# ---------------------------------------------------------------------------
# Suite counter logic — mirrors the counters in main()
# ---------------------------------------------------------------------------


def _counts(results: list) -> dict:
    """Replicate the exact counter logic from Console Client main()."""
    passed = sum(1 for r in results if r.ok and not r.skipped and not r.warn)
    warned = sum(1 for r in results if r.warn and not r.skipped)
    failed = sum(1 for r in results if not r.ok and not r.skipped and not r.warn)
    skipped = sum(1 for r in results if r.skipped)
    return {"passed": passed, "warned": warned, "failed": failed, "skipped": skipped}


def _make(*, ok: bool = False, warn: bool = False, skipped: bool = False):
    r = _StepResult("x")
    r.ok = ok
    r.warn = warn
    r.skipped = skipped
    return r


def test_counter_warn_does_not_count_as_failed():
    """A WARN result must not increment the failed counter."""
    results = [_make(warn=True)]
    c = _counts(results)
    assert c["failed"] == 0
    assert c["warned"] == 1
    assert c["passed"] == 0


def test_counter_warn_does_not_count_as_passed():
    """A WARN result must not inflate the passed counter."""
    results = [_make(ok=True, warn=True)]
    c = _counts(results)
    assert c["passed"] == 0
    assert c["warned"] == 1


def test_counter_fail_increments_failed():
    results = [_make(ok=False)]
    c = _counts(results)
    assert c["failed"] == 1
    assert c["warned"] == 0


def test_counter_mixed_suite_warn_does_not_cause_suite_fail():
    """Suite with one WARN and all others PASS must still report failed=0."""
    results = [
        _make(ok=True),
        _make(ok=True),
        _make(warn=True),  # advisory — must not block suite
        _make(ok=True),
    ]
    c = _counts(results)
    assert c["failed"] == 0
    assert c["warned"] == 1
    assert c["passed"] == 3
    any_failed = c["failed"] > 0
    assert not any_failed


# ---------------------------------------------------------------------------
# Semgrep parse-failure path: non-blocking by contract
# ---------------------------------------------------------------------------


def _run_semgrep_step_with_bad_json():
    """Run _step_semgrep() with a corrupt semgrep.json so the except branch fires."""
    with (
        patch.object(_mod, "_binary_available", return_value=True),
        patch.object(_mod, "_RESULTS_DIR", _RUNNER_DIR),
        patch.object(_mod, "_run", return_value=(0, "")),
        patch.object(Path, "exists", return_value=True),
        patch("pathlib.Path.read_text", return_value="NOT VALID JSON ]["),
    ):
        result = _mod._step_semgrep()
    return result


def test_semgrep_parse_failure_sets_warn_not_fail():
    """Semgrep parse failure must set warn=True (advisory), never ok=False (FAIL)."""
    result = _run_semgrep_step_with_bad_json()
    assert result.warn, "Semgrep parse failure must set warn=True"
    assert not result.skipped, "Semgrep parse failure must not mark as skipped"


def test_semgrep_parse_failure_does_not_block_suite():
    """Semgrep parse failure result must not count as suite failure."""
    result = _run_semgrep_step_with_bad_json()
    c = _counts([result])
    assert c["failed"] == 0, "Semgrep advisory failure must not appear in failed count"


def test_semgrep_parse_failure_note_contains_advisory():
    """Semgrep parse failure note must contain clear diagnostic info (parse failed + rc)."""
    result = _run_semgrep_step_with_bad_json()
    note_lower = result.note.lower()
    assert "parse failed" in note_lower or "rc=" in note_lower, (
        f"Semgrep parse-failure note must contain diagnostic info (parse failed / rc=); got: {result.note!r}"
    )


# ---------------------------------------------------------------------------
# Semgrep no-output-file path: network/auth failure — non-blocking by contract
# ---------------------------------------------------------------------------


def _run_semgrep_step_with_no_output_file():
    """Run _step_semgrep() simulating the real-world case where semgrep exits
    without writing semgrep.json (e.g. network unavailable for p/default rules)."""
    with (
        patch.object(_mod, "_binary_available", return_value=True),
        patch.object(_mod, "_RESULTS_DIR", _RUNNER_DIR),
        patch.object(_mod, "_run", return_value=(-1, "")),
        patch.object(Path, "exists", return_value=False),
    ):
        result = _mod._step_semgrep()
    return result


def test_semgrep_no_output_file_sets_warn_not_fail():
    """When semgrep produces no output file it must be advisory WARN, never FAIL."""
    result = _run_semgrep_step_with_no_output_file()
    assert result.warn, "No-output-file path must set warn=True"
    assert not result.skipped, "No-output-file path must not mark as skipped"


def test_semgrep_no_output_file_does_not_block_suite():
    """No-output-file path must not appear as a suite failure."""
    result = _run_semgrep_step_with_no_output_file()
    c = _counts([result])
    assert c["failed"] == 0, "No-output-file must not appear in failed count"


def test_pyright_advisory_note_uses_type_issue_wording(tmp_path):
    class Completed:
        stdout = json.dumps({"summary": {"errorCount": 1, "warningCount": 0}})
        stderr = ""
        returncode = 1

    with (
        patch.object(_mod, "_binary_available", return_value=True),
        patch.object(_mod, "_tool_available", return_value=True),
        patch.object(_mod, "_RESULTS_DIR", tmp_path),
        patch.object(_mod.subprocess, "run", return_value=Completed()),
    ):
        result = _mod._step_pyright()

    assert result.ok
    assert result.note == "pyright advisory only: 1 type issue(s), 0 warning(s)"
    assert "error(s)" not in result.note


def test_live_tests_collect_coverage_xml_without_terminal_table(monkeypatch, tmp_path):
    live_dir = tmp_path / "live"
    live_dir.mkdir()

    monkeypatch.setattr(_mod, "_TESTS_LIVE", live_dir)
    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_is_port_reachable", lambda _host, _port: True)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: True)

    def fake_run(*_args, **_kwargs):
        (tmp_path / "pytest-live.xml").write_text(
            '<testsuite tests="1" failures="0" errors="0" skipped="0"></testsuite>\n',
            encoding="utf-8",
        )
        return 0, "1 passed"

    with patch.object(_mod, "_run", side_effect=fake_run) as run_cmd:
        result = _mod._step_live_tests(None)

    assert result.ok
    args = run_cmd.call_args.args[0]
    assert f"--cov-report=xml:{tmp_path / 'coverage-live.xml'}" in args
    assert "--cov-report=term-missing" not in args
    assert "--cov-fail-under=0" in args
    assert run_cmd.call_args.kwargs["extra_env"]["COVERAGE_FILE"] == str(tmp_path / ".coverage-live")


@pytest.mark.parametrize(("failed", "preserve"), [(False, False), (True, False), (False, True)])
def test_run_workspace_cleanup_respects_result_and_preservation(monkeypatch, tmp_path, failed, preserve):
    monkeypatch.setattr(_mod, "_HERE", tmp_path)
    for name in ("_RESULTS_DIR", "_DEFAULT_JUNIT", "_TMP_DIR"):
        monkeypatch.setattr(_mod, name, getattr(_mod, name))
    monkeypatch.setattr(_mod, "_inside_venv", lambda: True)
    monkeypatch.setattr(_mod, "_sanity_checks", lambda: [])
    monkeypatch.setattr(_mod, "_ensure_server", lambda: None)
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py", "--phase2"])
    monkeypatch.setenv("IJT_CONSOLE_RUN_TMP", "")
    monkeypatch.setenv("IJT_PRESERVE_TEST_ARTIFACTS", "1" if preserve else "0")

    def fake_live(*_args, **_kwargs):
        (_mod._TMP_DIR / "evidence").write_text("active", encoding="utf-8")
        (_mod._RESULTS_DIR / ".coverage-live").write_text("coverage", encoding="utf-8")
        result = _mod._StepResult("live")
        result.ok = not failed
        return result

    monkeypatch.setattr(_mod, "_step_live_tests", fake_live)
    assert _mod.main() == int(failed)
    assert (_mod._RESULTS_DIR / ".coverage-live").is_file()
    assert (_mod._TMP_DIR / "evidence").exists() == (failed or preserve)


def test_simulator_tmp_dir_respects_env_override(monkeypatch, tmp_path):
    override_root = tmp_path / "custom_sim_root"
    nested_here = tmp_path / "repo" / "OPC_UA_Clients" / "Release2" / "IJT_Console_Client"
    nested_here.mkdir(parents=True)
    run_tmp = nested_here / "tmp" / "runs" / "30c98ea06e3342f58b5a236bd01de548"
    monkeypatch.setattr(_mod, "_HERE", nested_here)
    monkeypatch.setattr(_mod, "_TMP_DIR", run_tmp)
    monkeypatch.setenv("IJT_SIMULATOR_TMP_DIR", str(override_root))
    monkeypatch.delenv("IJT_PRESERVE_TEST_ARTIFACTS", raising=False)

    sim_dir = _mod._simulator_tmp_dir(40461)

    assert sim_dir.parent == override_root
    assert sim_dir.name == "_ijt_con_sim_40461_30c98ea0"


def test_simulator_tmp_dir_uses_short_temp_on_windows(monkeypatch):
    nested_here = Path("/a/repo/OPC_UA_Clients/Release2/IJT_Console_Client")
    run_tmp = nested_here / "tmp" / "runs" / "abcdef1234567890"
    monkeypatch.setattr(_mod, "_HERE", nested_here)
    monkeypatch.setattr(_mod, "_TMP_DIR", run_tmp)
    monkeypatch.setattr(_mod.sys, "platform", "win32")
    monkeypatch.setattr(_mod.tempfile, "gettempdir", lambda: "/short_tmp")
    monkeypatch.delenv("IJT_SIMULATOR_TMP_DIR", raising=False)
    monkeypatch.delenv("IJT_PRESERVE_TEST_ARTIFACTS", raising=False)

    sim_dir = _mod._simulator_tmp_dir(40461)

    assert sim_dir.parent == Path("/short_tmp")
    assert sim_dir.name == "_ijt_con_sim_40461_abcdef12"


def test_simulator_tmp_dir_uses_run_tmp_on_posix(monkeypatch):
    nested_here = Path("/other_root/IJT_Console_Client")
    run_tmp = nested_here / "tmp" / "runs" / "abcdef1234567890"
    monkeypatch.setattr(_mod, "_HERE", nested_here)
    monkeypatch.setattr(_mod, "_TMP_DIR", run_tmp)
    monkeypatch.setattr(_mod.sys, "platform", "linux")
    monkeypatch.delenv("IJT_SIMULATOR_TMP_DIR", raising=False)
    monkeypatch.delenv("IJT_PRESERVE_TEST_ARTIFACTS", raising=False)

    sim_dir = _mod._simulator_tmp_dir(40461)

    assert sim_dir.parent == run_tmp
    assert sim_dir.name == "_ijt_con_sim_40461_abcdef12"


def test_opcua_security_step_fails_closed_on_missing_or_all_skipped_junit(monkeypatch, tmp_path):
    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: False)

    # 1. Missing JUnit despite exit 0 -> fails closed.
    monkeypatch.setattr(_mod, "_run", lambda _cmd, **_kw: (0, "39 passed"))
    missing = _mod._step_opcua_security_tests("console-client-opcua-security-windows", "windows", 40477)
    assert not missing.ok
    assert "missing or invalid OPC UA security JUnit report" in missing.note

    # 2. All tests skipped despite exit 0 -> fails closed.
    def _all_skipped(cmd, **_kw):
        for arg in cmd:
            if isinstance(arg, str) and arg.startswith("--junitxml="):
                Path(arg.split("=", 1)[1]).write_text(
                    '<testsuite tests="3" failures="0" errors="0" skipped="3">'
                    '<testcase name="a"><skipped/></testcase>'
                    '<testcase name="b"><skipped/></testcase>'
                    '<testcase name="c"><skipped/></testcase></testsuite>\n',
                    encoding="utf-8",
                )
        return 0, "3 skipped"

    monkeypatch.setattr(_mod, "_run", _all_skipped)
    skipped = _mod._step_opcua_security_tests("console-client-opcua-security-windows", "windows", 40477)
    assert not skipped.ok
    assert "no OPC UA security tests passed" in skipped.note


def test_console_junit_parser_rejects_empty_testsuites_and_parent_suite_contradiction(tmp_path):
    empty_root = tmp_path / "empty-root.xml"
    empty_root.write_text('<testsuites tests="1" failures="0" errors="0"/>\n', encoding="utf-8")
    assert _mod._read_junit_counts(empty_root) is None

    parent_fail = tmp_path / "parent-fail.xml"
    parent_fail.write_text(
        '<testsuite tests="1" failures="1" errors="0">'
        '<testsuite tests="1" failures="0" errors="0"><testcase name="a"/></testsuite>'
        "</testsuite>\n",
        encoding="utf-8",
    )
    assert _mod._read_junit_counts(parent_fail) is None


def test_prune_old_run_results_keeps_newest_and_active_dir(monkeypatch, tmp_path):
    runs_root = tmp_path / "test-results" / "runs"
    runs_root.mkdir(parents=True)
    dirs = []
    for idx in range(5):
        d = runs_root / f"run-{idx}"
        d.mkdir()
        os.utime(d, (1000 + idx, 1000 + idx))
        dirs.append(d)
    monkeypatch.setattr(_mod, "_HERE", tmp_path)
    monkeypatch.setattr(_mod, "_RESULTS_DIR", dirs[0])

    _mod._prune_old_run_results(keep=2)

    remaining = sorted(p.name for p in runs_root.iterdir() if p.is_dir())
    assert remaining == ["run-0", "run-3", "run-4"]


def test_launch_simulator_exits_fast_when_process_crashes_early(monkeypatch, tmp_path):
    src_dir = tmp_path / "sim_src"
    src_dir.mkdir()
    exe = src_dir / "opcua_ijt_demo_application.exe"
    exe.write_text("stub", encoding="utf-8")
    sim_copy = tmp_path / "sim_copy"

    class _DeadProc:
        returncode = 1

        def poll(self):
            return self.returncode

        def terminate(self):
            raise AssertionError("terminate should not be called when process already exited")

    sleep_calls: list[float] = []
    results_dir = tmp_path / "results"
    monkeypatch.setattr(_mod, "_RESULTS_DIR", results_dir)
    monkeypatch.setattr(_mod, "_server_tmp_dir", None)
    monkeypatch.setattr(_mod, "_simulator_tmp_dir", lambda _port: sim_copy)
    monkeypatch.setattr(_mod, "_is_port_reachable", lambda *_args: False)
    monkeypatch.setattr(_mod.subprocess, "Popen", lambda *_args, **_kwargs: _DeadProc())
    monkeypatch.setattr(_mod.time, "sleep", lambda sec: sleep_calls.append(sec))
    monkeypatch.delenv("IJT_PRESERVE_TEST_ARTIFACTS", raising=False)

    assert _mod._launch_simulator_on_port(40461, str(exe)) is None
    assert sleep_calls == []
    assert sim_copy.exists()
    assert _mod._server_tmp_dir == sim_copy
    assert (results_dir / "simulator-40461.log").is_file()


def test_live_tests_fail_when_server_unreachable(monkeypatch):
    monkeypatch.setattr(_mod, "_is_port_reachable", lambda _host, _port: False)
    result = _mod._step_live_tests(None)
    assert not result.ok
    assert not result.skipped
    assert "server not reachable" in result.note


def test_live_tests_fail_when_live_directory_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(_mod, "_is_port_reachable", lambda _host, _port: True)
    monkeypatch.setattr(_mod, "_TESTS_LIVE", tmp_path / "missing_live")
    monkeypatch.setattr(_mod, "_TESTS_DIR", tmp_path / "missing_tests")
    result = _mod._step_live_tests(None)
    assert not result.ok
    assert not result.skipped
    assert result.note == "no live tests found"


@pytest.mark.parametrize("output", ["18 skipped, 39 deselected in 0.80s", "0 passed, 18 skipped in 0.80s", ""])
def test_live_tests_fail_when_all_tests_skip(monkeypatch, tmp_path, output):
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    monkeypatch.setattr(_mod, "_TESTS_LIVE", live_dir)
    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_is_port_reachable", lambda _host, _port: True)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: False)

    def fake_run(_cmd, **_kwargs):
        (tmp_path / "pytest-live.xml").write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites><testsuite name="pytest" tests="18" errors="0" failures="0" skipped="18" /></testsuites>',
            encoding="utf-8",
        )
        return 0, output

    with patch.object(_mod, "_run", side_effect=fake_run):
        result = _mod._step_live_tests(None)
    assert not result.ok
    assert not result.skipped
    assert "no live tests passed" in result.note


def test_live_tests_pass_with_quiet_output_when_junit_records_passes(monkeypatch, tmp_path):
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    monkeypatch.setattr(_mod, "_TESTS_LIVE", live_dir)
    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_is_port_reachable", lambda _host, _port: True)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: False)

    def fake_run(_cmd, **_kwargs):
        (tmp_path / "pytest-live.xml").write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites><testsuite name="pytest" tests="18" errors="0" failures="0" skipped="0" /></testsuites>',
            encoding="utf-8",
        )
        return 0, ".................."

    with patch.object(_mod, "_run", side_effect=fake_run):
        result = _mod._step_live_tests(None)

    assert result.ok
    assert not result.skipped
    assert result.note == "18 passed"


def test_live_tests_fail_when_junit_records_only_skips(monkeypatch, tmp_path):
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    monkeypatch.setattr(_mod, "_TESTS_LIVE", live_dir)
    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_is_port_reachable", lambda _host, _port: True)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: False)

    def fake_run(_cmd, **_kwargs):
        (tmp_path / "pytest-live.xml").write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites><testsuite name="pytest" tests="18" errors="0" failures="0" skipped="18" /></testsuites>',
            encoding="utf-8",
        )
        return 0, "ssssssssssssssssss"

    with patch.object(_mod, "_run", side_effect=fake_run):
        result = _mod._step_live_tests(None)

    assert not result.ok
    assert not result.skipped
    assert result.note == "no live tests passed (0 passed, 18 skipped)"


def test_force_rmtree_propagates_persistent_oserror(monkeypatch, tmp_path):
    target = tmp_path / "locked_dir"
    target.mkdir()
    locked = target / "file.txt"
    locked.write_text("x", encoding="utf-8")

    def fake_rmtree(_path, *, onexc):
        def always_fail(_fpath):
            raise PermissionError("still locked")

        onexc(always_fail, str(locked), PermissionError("locked"))

    monkeypatch.setattr(_mod.shutil, "rmtree", fake_rmtree)
    monkeypatch.setattr(_mod.time, "sleep", lambda _sec: None)

    with pytest.raises(PermissionError, match="still locked"):
        _mod._force_rmtree(target)


@pytest.mark.parametrize(("failed", "preserve"), [(False, False), (True, False), (False, True)])
def test_main_cleans_external_server_tmp_dir_only_on_unpreserved_pass(monkeypatch, tmp_path, failed, preserve):
    monkeypatch.setattr(_mod, "_HERE", tmp_path)
    for name in ("_RESULTS_DIR", "_DEFAULT_JUNIT", "_TMP_DIR", "_server_tmp_dir"):
        monkeypatch.setattr(_mod, name, getattr(_mod, name))
    monkeypatch.setattr(_mod, "_inside_venv", lambda: True)
    monkeypatch.setattr(_mod, "_sanity_checks", lambda: [])
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py", "--phase2"])
    monkeypatch.setenv("IJT_CONSOLE_RUN_TMP", "")
    monkeypatch.setenv("IJT_PRESERVE_TEST_ARTIFACTS", "1" if preserve else "0")

    sim_dir = tmp_path / "_ijt_con_sim_40461_test"
    sim_dir.mkdir()
    (sim_dir / "state.txt").write_text("running", encoding="utf-8")

    def fake_ensure_server():
        _mod._server_tmp_dir = sim_dir
        return None

    def fake_live(*_args, **_kwargs):
        result = _mod._StepResult("live")
        result.ok = not failed
        return result

    monkeypatch.setattr(_mod, "_ensure_server", fake_ensure_server)
    monkeypatch.setattr(_mod, "_step_live_tests", fake_live)

    assert _mod.main() == int(failed)
    assert sim_dir.exists() == (failed or preserve)
    assert _mod._server_tmp_dir is None


def test_unit_tests_use_run_owned_coverage(monkeypatch, tmp_path):
    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: True)
    with patch.object(_mod, "_run", return_value=(0, "1 passed")) as run_cmd:
        result = _mod._step_unit_tests(None)
    assert result.ok
    assert run_cmd.call_args.kwargs["extra_env"]["COVERAGE_FILE"] == str(tmp_path / ".coverage-unit")


@pytest.mark.parametrize("preserve", [False, True])
def test_isolated_pytest_cleanup_does_not_remove_other_run(monkeypatch, tmp_path, preserve):
    spec = importlib.util.spec_from_file_location("console_conftest_review", _RUNNER_DIR / "conftest.py")
    assert spec and spec.loader
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)
    owned = tmp_path / "runs" / "owned"
    other = tmp_path / "runs" / "other" / "pytest" / "active"
    other.parent.mkdir(parents=True)
    other.write_text("active", encoding="utf-8")
    monkeypatch.setenv("IJT_CONSOLE_RUN_TMP", str(owned))
    monkeypatch.setenv("IJT_PRESERVE_TEST_ARTIFACTS", "1" if preserve else "0")
    monkeypatch.delenv("IJT_USE_SYSTEM_BASETEMP", raising=False)
    config = SimpleNamespace(option=SimpleNamespace(basetemp=None))
    conftest.pytest_configure(config)
    assert Path(config.option.basetemp).parent == owned
    conftest._sessionfinish_cleanup(SimpleNamespace(config=config))
    assert other.read_text(encoding="utf-8") == "active"


def test_parallel_console_runners_keep_each_others_files(tmp_path):
    source = _RUNNER_DIR / "run_all_tests.py"
    code = """
import importlib.util, os, sys, time
from pathlib import Path
source, workspace, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
spec = importlib.util.spec_from_file_location("isolated_console_runner", source)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module._HERE = workspace
module._TESTS_LIVE = workspace
module._inside_venv = lambda: True
module._sanity_checks = lambda: []
module._ensure_server = lambda: None
module._is_port_reachable = lambda *_args: True
module._tool_available = lambda *_args: False
def fake_run(_cmd, **kwargs):
    coverage = Path(kwargs["extra_env"]["COVERAGE_FILE"])
    coverage.write_text(mode, encoding="utf-8")
    marker = module._TMP_DIR / "active"
    marker.write_text(mode, encoding="utf-8")
    if mode == "live":
        (module._RESULTS_DIR / "pytest-live.xml").write_text(
            '<testsuite tests="1" failures="0" errors="0" skipped="0"></testsuite>\\n',
            encoding="utf-8",
        )
        (workspace / "ready").write_text("ready", encoding="utf-8")
        deadline = time.monotonic() + 30
        while not (workspace / "done").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not (workspace / "done").exists() or not coverage.exists() or not marker.exists():
            return 1, "other runner removed active files"
    else:
        for arg in _cmd:
            if isinstance(arg, str) and arg.startswith("--junitxml="):
                Path(arg.split("=", 1)[1]).write_text(
                    '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="t1"/></testsuite>\\n',
                    encoding="utf-8",
                )
        (workspace / "done").write_text("done", encoding="utf-8")
    return 0, "1 passed"
module._run = fake_run
os.environ.pop("IJT_PRESERVE_TEST_ARTIFACTS", None)
sys.argv = ["run_all_tests.py", "--phase2" if mode == "live" else "--opcua-security"]
raise SystemExit(module.main())
"""
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    live = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(source), str(tmp_path), "live"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "ready").exists() and live.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (tmp_path / "ready").exists()
        security = subprocess.run(
            [sys.executable, "-B", "-c", code, str(source), str(tmp_path), "security"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
            check=False,
        )
        output, _ = live.communicate(timeout=30)
        assert security.returncode == 0, security.stdout + security.stderr
        assert live.returncode == 0, output
        reports = list((tmp_path / "test-results" / "runs").iterdir())
        assert len(reports) == 2
        assert sum((report / ".coverage-live").is_file() for report in reports) == 1
        assert sum((report / ".coverage-security").is_file() for report in reports) == 1
    finally:
        if live.poll() is None:
            live.kill()
            live.communicate()


def test_parallel_real_pytest_sessions_use_owned_coverage_and_tmp(tmp_path):
    test_file = tmp_path / "test_barrier.py"
    test_file.write_text(
        "import os, time\n"
        "from pathlib import Path\n"
        "import run_all_tests\n"
        "def test_overlap(tmp_path):\n"
        "    root = Path(os.environ['CONSOLE_TEST_BARRIER'])\n"
        "    own = os.environ['CONSOLE_TEST_ID']\n"
        "    (tmp_path / 'active').write_text(own)\n"
        "    (root / own).write_text('ready')\n"
        "    deadline = time.monotonic() + 30\n"
        "    while len(list(root.glob('ready-*'))) < 2 and time.monotonic() < deadline:\n"
        "        time.sleep(0.05)\n"
        "    assert len(list(root.glob('ready-*'))) == 2\n"
        "    assert (tmp_path / 'active').read_text() == own\n",
        encoding="utf-8",
    )
    processes = []
    try:
        for suffix in ("one", "two"):
            name = f"ready-{suffix}"
            work = tmp_path / f"work-{suffix}"
            work.mkdir()
            env = os.environ.copy()
            env.update(
                IJT_CONSOLE_RUN_TMP=str(work),
                IJT_PRESERVE_TEST_ARTIFACTS="0",
                COVERAGE_FILE=str(work / ".coverage"),
                CONSOLE_TEST_BARRIER=str(tmp_path),
                CONSOLE_TEST_ID=name,
                PYTHONDONTWRITEBYTECODE="1",
            )
            env.pop("IJT_USE_SYSTEM_BASETEMP", None)
            processes.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "pytest",
                        "-c",
                        str(_RUNNER_DIR / "pyproject.toml"),
                        "-p",
                        "conftest",
                        "-p",
                        "no:cacheprovider",
                        "--cov=run_all_tests",
                        "--cov-fail-under=0",
                        "--cov-report=",
                        "-q",
                        str(test_file),
                    ],
                    cwd=_RUNNER_DIR,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            )
        for process in processes:
            output, _ = process.communicate(timeout=45)
            assert process.returncode == 0, output
        assert all((tmp_path / f"work-{suffix}" / ".coverage").is_file() for suffix in ("one", "two"))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()


def test_semgrep_no_output_file_note_mentions_network():
    """No-output-file note must mention network or authentication so the cause is clear."""
    result = _run_semgrep_step_with_no_output_file()
    note_lower = result.note.lower()
    assert "network" in note_lower or "auth" in note_lower, (
        f"No-output-file note must mention network/auth; got: {result.note!r}"
    )


# ---------------------------------------------------------------------------


def _run_semgrep_step_with_findings(findings: list):
    payload = {"results": findings, "errors": []}

    with (
        patch.object(_mod, "_binary_available", return_value=True),
        patch.object(_mod, "_is_https_reachable", return_value=True),
        patch.object(_mod, "_RESULTS_DIR", _RUNNER_DIR),
        patch.object(_mod, "_run", return_value=(0, "")),
        patch.object(Path, "exists", return_value=True),
        patch("pathlib.Path.read_text", return_value=json.dumps(payload)),
    ):
        result = _mod._step_semgrep()
    return result


def test_semgrep_no_findings_is_pass():
    result = _run_semgrep_step_with_findings(findings=[])
    assert result.ok
    assert not result.warn
    assert not result.skipped


def test_semgrep_warnings_only_is_warn_not_fail():
    """Advisory warnings from Semgrep must produce WARN, not FAIL."""
    warn_finding = {"extra": {"severity": "WARNING"}, "check_id": "w1", "path": "x.py", "start": {"line": 1}}
    result = _run_semgrep_step_with_findings(findings=[warn_finding])
    assert result.warn, "Semgrep warnings must set warn=True"
    assert result.ok, "Semgrep warnings: ok should remain True (non-blocking)"
    c = _counts([result])
    assert c["failed"] == 0


def test_semgrep_errors_is_fail():
    """Semgrep ERROR findings are real code defects — must produce FAIL."""
    error_finding = {"extra": {"severity": "ERROR"}, "check_id": "e1", "path": "x.py", "start": {"line": 1}}
    result = _run_semgrep_step_with_findings(findings=[error_finding])
    assert not result.ok, "Semgrep ERROR findings must set ok=False (blocking)"
    assert not result.warn
    c = _counts([result])
    assert c["failed"] == 1


@pytest.mark.parametrize(
    "bad_xml",
    [
        '<testsuite tests="1" failures="0" errors="0" skipped="0">',
        '<testsuite tests="1" failures="-1" errors="0" skipped="2"/>',
        '<testsuites tests="1" failures="1"><testsuite tests="1" failures="0" errors="0" skipped="0"/></testsuites>',
        '<!DOCTYPE foo [<!ENTITY xxe "bar">]><testsuite tests="1" failures="0" errors="0" skipped="0"/>',
    ],
)
def test_console_junit_parser_rejects_malformed_root_mismatch_and_dtd(tmp_path, bad_xml):
    xml_path = tmp_path / "bad.xml"
    xml_path.write_text(bad_xml, encoding="utf-8")
    assert _mod._read_junit_counts(xml_path) is None


def test_console_junit_parser_counts_testcase_level_skips_and_fails_live_step(monkeypatch, tmp_path):
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    monkeypatch.setattr(_mod, "_TESTS_LIVE", live_dir)
    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_is_port_reachable", lambda _host, _port: True)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: False)

    def _all_skipped_testcase(*_args, **_kwargs):
        (tmp_path / "pytest-live.xml").write_text(
            '<testsuite tests="1" failures="0" errors="0"><testcase name="t"><skipped/></testcase></testsuite>\n',
            encoding="utf-8",
        )
        return 0, "1 skipped"

    with patch.object(_mod, "_run", side_effect=_all_skipped_testcase):
        result = _mod._step_live_tests(None)

    assert not result.ok
    assert "no live tests passed" in result.note


def test_console_live_step_fails_closed_when_junit_missing_even_with_passing_stdout(monkeypatch, tmp_path):
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    monkeypatch.setattr(_mod, "_TESTS_LIVE", live_dir)
    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_is_port_reachable", lambda _host, _port: True)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: False)

    with patch.object(_mod, "_run", return_value=(0, "1 failed, 18 passed")):
        result = _mod._step_live_tests(None)

    assert not result.ok
    assert "missing or invalid live JUnit report" in result.note
