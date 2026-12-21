"""
Unit tests for _StepResult (run_all_tests.py runner infrastructure).

Guards the PASS / WARN / FAIL / SKIP / INCOMPLETE state model so advisory tools
like Semgrep can never accidentally block the suite.

Key invariants tested:
  - warn=True  → shows as WARN, excluded from both passed and failed counts
  - ok=False   → shows as FAIL, counted in failed (blocks suite)
  - ok=True    → shows as PASS, counted in passed
  - skipped=True → shows as SKIP, excluded from all outcome counts
  - incomplete=True → shows as INCOMPLETE, excluded from pass/fail and exits 6
  - Semgrep parse-failure path produces warn=True (non-blocking by design)
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Import _StepResult from run_all_tests.py (the runner script, not a package)
# ---------------------------------------------------------------------------

_RUNNER_DIR = Path(__file__).parents[2]  # = IJT_Test_Client/
sys.path.insert(0, str(_RUNNER_DIR))
_mod = importlib.import_module("run_all_tests")
# Assign as Any so mypy can resolve attribute access on dynamically-imported class
_StepResult: Any = _mod._StepResult


def test_unit_tests_use_extended_timeout(monkeypatch, tmp_path):
    unit_dir = tmp_path / "tests" / "unit"
    unit_dir.mkdir(parents=True)
    monkeypatch.setattr(_mod, "_HERE", tmp_path)
    monkeypatch.setattr(_mod, "_RESULTS_DIR", tmp_path)
    monkeypatch.setattr(_mod, "_tool_available", lambda _name: False)
    with patch.object(_mod, "_run", return_value=(0, "1 passed")) as run_cmd:
        result = _mod._step_unit_tests()
    assert result.ok
    assert run_cmd.call_args.kwargs["timeout"] == 600
    assert run_cmd.call_args.kwargs["timeout_label"] == "pytest unit"


def test_clean_pytest_remainder_removes_only_separator():
    assert _mod._clean_pytest_remainder(["--", "-k", "request_results"]) == ["-k", "request_results"]
    assert _mod._clean_pytest_remainder(None) == []


@pytest.mark.parametrize("missing", [False, True])
def test_manifest_error_names_profile_field_and_endpoint_preserving_recheck(tmp_path, monkeypatch, capsys, missing):
    from helpers import runner_plan
    from helpers.sut_manifest import SutManifestError

    profile = tmp_path / "owner's $controller.yaml"
    endpoint = "opc.tcp://reviewed-controller:40451"
    monkeypatch.setattr(
        sys, "argv", ["run_all_tests.py", "--profile", str(profile), "--endpoint", endpoint, "--preflight-only"]
    )
    monkeypatch.setattr(_mod, "_handle_subcommands", lambda: None)
    for name in (
        "_cleanup_caches",
        "_prepare_tmp_dir",
        "ensure_venv",
        "install_requirements",
        "_ensure_precommit_hooks",
        "_relaunch_if_needed",
    ):
        monkeypatch.setattr(_mod, name, lambda *args: None)

    def reject_plan(args):
        if missing:
            raise FileNotFoundError(str(profile))
        raise SutManifestError("connection.endpoint must be configured")

    monkeypatch.setattr(runner_plan, "resolve_run_plan", reject_plan)
    assert _mod.main() == 2
    output = capsys.readouterr().out
    assert f"Profile file: {profile}" in output
    assert "--profile '" + str(profile).replace("'", "''") + "'" in output
    assert f"--endpoint '{endpoint}' --preflight-only" in output
    assert ("not found" if missing else "connection.endpoint must be configured") in output
    assert "without relaxing claims, security or risk approvals" in output


def test_ad_hoc_endpoint_evidence_dir_is_a_legal_windows_name(tmp_path):
    """``--endpoint`` without a manifest uses source_path '<default>', which Windows cannot create."""
    assert _mod._filesystem_profile_name("<default>") == "default"
    assert _mod._filesystem_profile_name(None) == "default"
    assert _mod._filesystem_profile_name("") == "default"
    assert _mod._filesystem_profile_name(str(Path("profiles") / "controller.sut.yaml")) == "controller.sut"

    run_dir = _mod._make_unique_run_dir(tmp_path, "<default>")
    assert run_dir.is_dir()
    assert run_dir.parent.name == "_default_"
    assert "<" not in run_dir.name and ">" not in run_dir.parent.name


# ---------------------------------------------------------------------------
# _StepResult state model
# ---------------------------------------------------------------------------


def test_default_state_is_fail():
    """Freshly created _StepResult defaults to FAIL with no advisory states."""
    r = _StepResult("label")
    assert not r.ok
    assert not r.warn
    assert not r.skipped
    assert not r.incomplete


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


def test_target_server_profile_parser_flags():
    parser = _mod._build_parser()

    args = parser.parse_args(["--target-server-profile", "profile.yaml", "--target-server-preflight-strict"])

    assert args.target_server_profile == "profile.yaml"
    assert args.target_server_preflight_strict is True


def test_pip_audit_timeout_is_advisory_skip():
    timeout_output = "[TIMEOUT] Command exceeded 30s limit: pip-audit\n"
    with (
        patch.object(_mod, "_ensure_python_tool", return_value=(True, "")),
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


def test_sync_environment_runs_uv_sync(monkeypatch, tmp_path):
    venv = tmp_path / ".venv_test"
    venv.mkdir()
    commands: list[list[str]] = []

    def fake_check_call(cmd, **kwargs):
        commands.append(list(cmd))

    monkeypatch.setattr(_mod, "VENV", venv)
    monkeypatch.setattr(_mod, "ensure_uv", lambda project: "managed-uv")
    monkeypatch.setattr(_mod.subprocess, "check_call", fake_check_call)
    monkeypatch.delenv("SKIP_VENV_INSTALL", raising=False)

    _mod._sync_environment(venv)

    assert commands
    assert commands[0][1] == "sync"
    assert "--locked" in commands[0]
    assert "--group" in commands[0]
    assert "dev" in commands[0]


def test_sync_environment_verifies_skip_env(monkeypatch, tmp_path):
    venv = tmp_path / ".venv_test"
    venv.mkdir()
    commands: list[list[str]] = []

    def fake_check_call(cmd, **kwargs):
        commands.append(list(cmd))

    monkeypatch.setattr(_mod, "VENV", venv)
    monkeypatch.setattr(_mod, "ensure_uv", lambda project: "managed-uv")
    monkeypatch.setattr(_mod.subprocess, "check_call", fake_check_call)
    monkeypatch.setenv("SKIP_VENV_INSTALL", "1")

    _mod._sync_environment(venv)

    assert commands == [["managed-uv", "sync", "--check", "--locked", "--group", "dev"]]


def test_sync_environment_rejects_stale_skip_env(monkeypatch, tmp_path):
    venv = tmp_path / ".venv_test"
    venv.mkdir()

    monkeypatch.setattr(_mod, "VENV", venv)
    monkeypatch.setattr(_mod, "ensure_uv", lambda project: "managed-uv")
    monkeypatch.setattr(
        _mod.subprocess,
        "check_call",
        lambda *args, **kwargs: (_ for _ in ()).throw(_mod.subprocess.CalledProcessError(1, args[0])),
    )
    monkeypatch.setenv("SKIP_VENV_INSTALL", "1")

    with pytest.raises(RuntimeError, match="Unset SKIP_VENV_INSTALL"):
        _mod._sync_environment(venv)


def test_phase1_mypy_runs_ci_equivalent_command():
    with (
        patch.object(_mod, "_ensure_python_tool", return_value=(True, "")),
        patch.object(Path, "write_text", return_value=None),
        patch.object(_mod, "_run", return_value=(0, "Success: no issues found")) as run_cmd,
    ):
        result = _mod._step_mypy()

    assert result.ok
    command = run_cmd.call_args.args[0]
    assert command == [
        sys.executable,
        "-m",
        "mypy",
        ".",
        "--ignore-missing-imports",
        "--no-error-summary",
    ]


def test_phase1_mypy_blocks_on_type_errors():
    with (
        patch.object(_mod, "_ensure_python_tool", return_value=(True, "")),
        patch.object(Path, "write_text", return_value=None),
        patch.object(_mod, "_run", return_value=(1, "type error")) as run_cmd,
    ):
        result = _mod._step_mypy()

    assert not result.ok
    assert "mypy exited with code 1" in result.note
    command = run_cmd.call_args.args[0]
    assert "--ignore-missing-imports" in command
    assert "--no-error-summary" in command


# ---------------------------------------------------------------------------
# Suite counter logic — mirrors the counters in main()
# ---------------------------------------------------------------------------


def _counts(results: list) -> dict:
    """Use the exact outcome aggregation used by Test Client main()."""
    return _mod._summarize_results(results)[0]


def _make(*, ok: bool = False, warn: bool = False, skipped: bool = False, incomplete: bool = False):
    r = _StepResult("x")
    r.ok = ok
    r.warn = warn
    r.skipped = skipped
    r.incomplete = incomplete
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


@pytest.mark.parametrize("colour,no_colour", [(False, False), (True, False), (True, True)])
def test_target_incomplete_exit_is_counted_and_rendered_distinctly(tmp_path, monkeypatch, colour, no_colour):
    from helpers import target_server_execution

    profile = SimpleNamespace(source_path=str(tmp_path / "profile.sut.yaml"))
    plan = SimpleNamespace(
        preflight_only=False,
        profile=profile,
        output_dir=tmp_path,
        endpoint="opc.tcp://offline-test:4840",
        endpoint_source="test",
        capabilities_file=None,
        capabilities_source="unset",
        mode="automated",
        interactive_prompts=False,
        skip_spec_tests=False,
        spec_tests_timeout=1,
        verbose=False,
    )
    evidence_dir = tmp_path / "evidence"
    monkeypatch.setattr(_mod, "_USE_COLOUR", colour)
    monkeypatch.setattr(target_server_execution, "_USE_COLOUR", False)
    if no_colour:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)

    def run_automated(*args, **kwargs):
        assert target_server_execution._USE_COLOUR is (colour and not no_colour)
        return 6

    with (
        patch.object(_mod, "_make_unique_run_dir", return_value=evidence_dir),
        patch.object(target_server_execution, "run_automated", side_effect=run_automated),
    ):
        result = _mod._step_target_run(plan)

    assert result.incomplete
    assert not result.ok
    assert "execution completed" in result.note
    assert "qualification INCOMPLETE (exit 6)" in result.note
    assert str(evidence_dir) in result.note

    messages: list[str] = []
    with patch.object(_mod, "_log", messages.append):
        result.print_line()
    assert "INCOMPLETE" in messages[0]

    counts, status, exit_code = _mod._summarize_results([result])
    assert counts == {"passed": 0, "warned": 0, "failed": 0, "skipped": 0, "incomplete": 1}
    assert status == "INCOMPLETE"
    assert exit_code == 6


def test_incomplete_state_is_excluded_from_passed_and_failed_counts():
    counts, status, exit_code = _mod._summarize_results([_make(ok=True, incomplete=True)])
    assert counts["passed"] == 0
    assert counts["failed"] == 0
    assert counts["incomplete"] == 1
    assert status == "INCOMPLETE"
    assert exit_code == 6


def test_incomplete_state_takes_precedence_over_advisory_warning():
    counts, status, exit_code = _mod._summarize_results([_make(warn=True, incomplete=True)])
    assert counts["warned"] == 0
    assert counts["incomplete"] == 1
    assert status == "INCOMPLETE"
    assert exit_code == 6


def test_real_failure_takes_precedence_over_incomplete_result():
    counts, status, exit_code = _mod._summarize_results([_make(incomplete=True), _make()])
    assert counts["incomplete"] == 1
    assert counts["failed"] == 1
    assert status == "FAIL"
    assert exit_code == 1


# ---------------------------------------------------------------------------
# Phase 2 live pytest runner
# ---------------------------------------------------------------------------


def test_live_tests_collect_default_coverage_without_fail_gate():
    """Live specification tests collect coverage XML without enforcing fail_under."""
    with (
        patch.object(_mod, "_tool_available", return_value=True),
        patch.object(_mod, "_print_test_count"),
        patch.object(_mod, "run_pytest", return_value=0) as run_pytest,
    ):
        result = _mod._step_live_tests([], skip_server_check=True)

    assert result.ok
    args = run_pytest.call_args.args[0]
    assert "specification_tests" in args
    assert "--cov=helpers" in args
    assert "--cov-append" in args
    assert "--cov-report=term-missing" not in args
    assert "--cov-fail-under=0" in args
    assert any(arg.startswith("--cov-report=xml:") and "coverage-combined.xml" in arg for arg in args)
    assert "--no-cov" not in args


def test_pyright_advisory_note_uses_type_issue_wording(tmp_path):
    class Completed:
        stdout = json.dumps({"summary": {"errorCount": 1, "warningCount": 0}})
        stderr = ""
        returncode = 1

    with (
        patch.object(_mod, "_ensure_cli_tool", return_value=(True, "")),
        patch.object(_mod, "_binary_available", return_value=True),
        patch.object(_mod, "_RESULTS_DIR", tmp_path),
        patch.object(_mod.subprocess, "run", return_value=Completed()),
    ):
        result = _mod._step_pyright()

    assert result.ok
    assert result.warn
    assert result.note == "pyright advisory only: 1 type issue(s), 0 warning(s)"
    assert "error(s)" not in result.note


def test_live_tests_respect_explicit_coverage_args():
    """Explicit forwarded coverage args are honored for one-off diagnostic runs."""
    with (
        patch.object(_mod, "_tool_available", return_value=True),
        patch.object(_mod, "_print_test_count"),
        patch.object(_mod, "run_pytest", return_value=0) as run_pytest,
    ):
        result = _mod._step_live_tests(["--cov=helpers", "conformance"], skip_server_check=True)

    assert result.ok
    args = run_pytest.call_args.args[0]
    assert "--cov=helpers" in args
    assert "--cov-append" not in args
    assert "--cov-fail-under=0" not in args
    assert "--no-cov" not in args


# ---------------------------------------------------------------------------
# Skip reason summary normalization
# ---------------------------------------------------------------------------


def test_print_live_test_counts_logs_unique_and_cu_counts(tmp_path, monkeypatch):
    cu_json = tmp_path / "cu-coverage-report.json"
    cu_json.write_text(
        json.dumps(
            {
                "summary": {"official_cu_count": 1, "extension_cus": []},
                "by_cu": {"ALPHA": {}},
                "tests": [{"nodeid": "t::a", "cus": ["ALPHA"], "outcome": "passed", "reason": ""}],
            }
        ),
        encoding="utf-8",
    )
    lines: list[str] = []
    monkeypatch.setattr(_mod, "_log", lambda msg="", *a, **kw: lines.append(str(msg)))
    _mod._print_live_test_counts(cu_json, None)
    text = "\n".join(lines)
    assert "Test counts (each test counted once; CU rows overlap):" in text
    assert "exercised=1" in text


def test_print_live_test_counts_is_silent_without_report(tmp_path, monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(_mod, "_log", lambda msg="", *a, **kw: lines.append(str(msg)))
    _mod._print_live_test_counts(tmp_path / "missing.json", None)
    assert lines == []


def test_skip_summary_formats_cu_not_supported_reason():
    reason = (
        "Skipped: Conformance unit 'send_joining_process' is not listed as supported "
        "for this server. Config file: simulator.sut.yaml"
    )
    assert _mod._summarize_skip_reason(reason) == "Method 'SendJoiningProcess' is not supported"


def test_skip_summary_formats_optional_method_reason():
    reason = "Skipped: Optional method 'SendJoiningProcess': Not Supported - skipping"
    assert _mod._summarize_skip_reason(reason) == "Method 'SendJoiningProcess' is not supported"


def test_skip_summary_formats_browse_name_reason():
    reason = "SetCalibration: Not Supported - cannot validate method signature"
    assert _mod._summarize_skip_reason(reason) == "Method 'SetCalibration' is not supported"


def test_skip_summary_formats_method_suffix_reason():
    reason = "AcknowledgeResults method: Not Supported - optional per spec"
    assert _mod._summarize_skip_reason(reason) == "Method 'AcknowledgeResults' is not supported"


def test_skip_summary_formats_raw_method_not_supported_reason():
    reason = "Skipped: Method 'AcknowledgeResults' is not supported NOT SUPPORTED"
    assert _mod._summarize_skip_reason(reason) == "Method 'AcknowledgeResults' is not supported"


def test_skip_summary_formats_raw_multi_method_not_supported_reason():
    reason = "Skipped: Methods 'GetFeedbackFileList', 'SendFeedback' are not supported NOT SUPPORTED"
    assert _mod._summarize_skip_reason(reason) == "Methods 'GetFeedbackFileList', 'SendFeedback' are not supported"


def test_skip_summary_formats_display_cu_without_double_ijt_prefix():
    reason = "Skipped: Conformance unit 'IJT Joint Design Data' is not supported NOT SUPPORTED"
    assert _mod._summarize_skip_reason(reason) == "Conformance unit 'IJT Joint Design Data' is not supported"


def test_skip_summary_groups_optional_companion_notes():
    reason = (
        "Skipped: COMPANION SPEC PROFILE NOTE - Optional JoiningProcessManagement method "
        "'DeleteJoiningProcess' is absent; dedicated method CU tracks server support"
    )
    assert (
        _mod._summarize_skip_reason(reason)
        == "Companion spec profile note: optional method checks are tracked by dedicated CUs"
    )


def test_skip_summary_leaves_non_method_not_supported_reason():
    reason = "ResultMetaData: Not Supported - covered by basic_result tests"
    assert _mod._summarize_skip_reason(reason) == reason


def test_skip_summary_trims_feature_not_supported_reason():
    reason = (
        "Skipped: IJT JoiningSystemConditionType NOT SUPPORTED - "
        "retained Acknowledgeable Conditions are not exposed by this server/package"
    )
    assert _mod._summarize_skip_reason(reason) == "Conformance unit 'IJT JoiningSystemConditionType' is not supported"


# ---------------------------------------------------------------------------
# Semgrep parse-failure path: non-blocking by contract
# ---------------------------------------------------------------------------


def _run_semgrep_step_with_bad_json():
    """Run _step_semgrep() with a corrupt semgrep.json so the except branch fires."""
    with (
        patch.object(_mod, "_binary_available", return_value=True),
        patch.object(_mod, "_ensure_cli_tool", return_value=(True, "")),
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
        patch.object(_mod, "_ensure_cli_tool", return_value=(True, "")),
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


def test_semgrep_no_output_file_note_mentions_network():
    """No-output-file note must mention network or authentication so the cause is clear."""
    result = _run_semgrep_step_with_no_output_file()
    note_lower = result.note.lower()
    assert "network" in note_lower or "auth" in note_lower, (
        f"No-output-file note must mention network/auth; got: {result.note!r}"
    )


# ---------------------------------------------------------------------------
# Semgrep findings paths
# ---------------------------------------------------------------------------


def _run_semgrep_step_with_findings(findings: list):
    payload = {"results": findings, "errors": []}

    with (
        patch.object(_mod, "_binary_available", return_value=True),
        patch.object(_mod, "_ensure_cli_tool", return_value=(True, "")),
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


# ---------------------------------------------------------------------------
# _maybe_generate_excel — flag handling and shared-baseline protection
# ---------------------------------------------------------------------------


def test_excel_never_is_skipped():
    result = _mod._maybe_generate_excel("never", tests_passed=True, explicit_junit_xml=None, excel_out=None)
    assert result.skipped
    assert "--excel=never" in result.note


def test_excel_on_success_skipped_after_failures():
    result = _mod._maybe_generate_excel("on-success", tests_passed=False, explicit_junit_xml=None, excel_out=None)
    assert result.skipped
    assert "on-success" in result.note


def test_excel_on_success_skips_incomplete_qualification():
    result = _mod._maybe_generate_excel(
        "on-success",
        tests_passed=True,
        explicit_junit_xml=None,
        excel_out=None,
        qualification_incomplete=True,
    )
    assert result.skipped
    assert "qualification incomplete" in result.note


def test_excel_report_receives_incomplete_qualification(tmp_path):
    xml = tmp_path / "pytest-live.xml"
    xml.write_text("<testsuite/>", encoding="utf-8")
    captured: dict = {}

    def _fake_step(xml_path, out_path, *, tests_passed, qualification_incomplete=False):
        captured["tests_passed"] = tests_passed
        captured["qualification_incomplete"] = qualification_incomplete
        return _StepResult("[POST] Excel report")

    with patch.object(_mod, "_step_excel_report", _fake_step):
        _mod._maybe_generate_excel(
            "always",
            tests_passed=False,
            explicit_junit_xml=str(xml),
            excel_out=str(tmp_path / "report.xlsx"),
            qualification_incomplete=True,
        )

    assert captured == {"tests_passed": False, "qualification_incomplete": True}


@pytest.mark.parametrize("excel_mode", ["always", "never", "on-success"])
def test_target_evidence_run_does_not_touch_shared_simulator_workbook(excel_mode, capsys):
    """A --profile/--endpoint run must not regenerate test-results/report.xlsx nor
    rewrite the shared report-baseline.json from target-server results."""
    called = {"ran": False}

    def _fail_if_called(*_a, **_kw):
        called["ran"] = True
        raise AssertionError("simulator Excel step must not run for a target evidence run")

    with patch.object(_mod, "_step_excel_report", _fail_if_called):
        result = _mod._maybe_generate_excel(
            excel_mode,
            tests_passed=True,
            explicit_junit_xml=None,
            excel_out=None,
            target_evidence_mode=True,
        )
    assert result is None
    assert called["ran"] is False
    assert "Excel report" not in capsys.readouterr().out


def test_simulator_excel_step_still_runs_when_not_target_mode(tmp_path):
    xml = tmp_path / "pytest-live.xml"
    xml.write_text("<testsuite/>", encoding="utf-8")
    captured: dict = {}

    def _fake_step(xml_path, out_path, *, tests_passed, qualification_incomplete=False):
        captured["out"] = out_path
        captured["tests_passed"] = tests_passed
        captured["qualification_incomplete"] = qualification_incomplete
        r = _StepResult("[POST] Excel report")
        r.ok = True
        return r

    with patch.object(_mod, "_step_excel_report", _fake_step):
        result = _mod._maybe_generate_excel(
            "always",
            tests_passed=True,
            explicit_junit_xml=str(xml),
            excel_out=str(tmp_path / "custom.xlsx"),
        )
    assert result.ok
    assert captured["out"] == Path(tmp_path / "custom.xlsx")
    assert captured["tests_passed"]
    assert not captured["qualification_incomplete"]


def test_simulator_excel_step_writes_shared_baseline():
    """The simulator lane owns test-results/report-baseline.json."""
    captured: dict = {}

    def _fake_run(cmd, cwd=None):
        captured["cmd"] = cmd
        return 0, ""

    with patch.object(_mod, "_run", _fake_run):
        _mod._step_excel_report(Path("x.xml"), Path("out.xlsx"), tests_passed=True)
    assert "--write-baseline" in captured["cmd"]


def test_excel_report_marks_incomplete_qualification():
    captured: dict = {}

    def _fake_run(cmd, cwd=None):
        captured["cmd"] = cmd
        return 0, ""

    with patch.object(_mod, "_run", _fake_run):
        _mod._step_excel_report(
            Path("x.xml"),
            Path("out.xlsx"),
            tests_passed=False,
            qualification_incomplete=True,
        )
    result_index = captured["cmd"].index("--run-result")
    assert captured["cmd"][result_index + 1] == "incomplete"


# ---------------------------------------------------------------------------
# Auto-simulator endpoint resolution
# ---------------------------------------------------------------------------


class TestAutoSimulatorEndpointResolution:
    """The resolved simulator endpoint must always reach the frozen run plan."""

    @pytest.fixture(autouse=True)
    def _isolated_server_env(self):
        """Restore the endpoint/manifest environment this runner mutates directly."""
        saved = {name: _mod.os.environ.get(name) for name in ("OPCUA_SERVER_URL", "OPCUA_CAPABILITIES_FILE")}
        yield
        for name, value in saved.items():
            if value is None:
                _mod.os.environ.pop(name, None)
            else:
                _mod.os.environ[name] = value

    def _reset_env(self, monkeypatch):
        monkeypatch.delenv("OPCUA_SERVER_URL", raising=False)
        monkeypatch.delenv("OPCUA_CAPABILITIES_FILE", raising=False)

    def test_already_running_simulator_publishes_the_default_endpoint(self, monkeypatch):
        self._reset_env(monkeypatch)
        monkeypatch.setattr(_mod, "_is_port_reachable", lambda host, port, timeout=2.0: True)
        monkeypatch.setattr(_mod, "_is_opcua_ready", lambda url, timeout_s=10.0: True)

        assert _mod._ensure_server() is None
        assert _mod.os.environ["OPCUA_SERVER_URL"] == f"opc.tcp://localhost:{_mod._OPCUA_SERVER_PORT}"

    def test_already_running_simulator_adopts_the_simulator_manifest(self, monkeypatch):
        self._reset_env(monkeypatch)
        monkeypatch.setattr(_mod, "_is_port_reachable", lambda host, port, timeout=2.0: True)
        monkeypatch.setattr(_mod, "_is_opcua_ready", lambda url, timeout_s=10.0: True)

        _mod._ensure_server()
        assert _mod.os.environ["OPCUA_CAPABILITIES_FILE"].endswith("simulator.sut.yaml")

    def test_open_port_without_handshake_publishes_no_endpoint(self, monkeypatch):
        self._reset_env(monkeypatch)
        monkeypatch.setattr(_mod, "_is_port_reachable", lambda host, port, timeout=2.0: True)
        monkeypatch.setattr(_mod, "_is_opcua_ready", lambda url, timeout_s=10.0: False)

        assert _mod._ensure_server() is None
        assert "OPCUA_SERVER_URL" not in _mod.os.environ

    def test_caller_managed_endpoint_is_left_alone(self, monkeypatch):
        self._reset_env(monkeypatch)
        monkeypatch.setenv("OPCUA_SERVER_URL", "opc.tcp://elsewhere:40451")

        assert _mod._ensure_server() is None
        assert _mod.os.environ["OPCUA_SERVER_URL"] == "opc.tcp://elsewhere:40451"

    def test_newly_launched_simulator_publishes_its_endpoint(self, monkeypatch, tmp_path):
        self._reset_env(monkeypatch)
        exe = tmp_path / "opcua_ijt_demo_application.exe"
        exe.write_text("binary", encoding="utf-8")

        monkeypatch.setattr(_mod.shutil, "copytree", lambda src, dst: Path(dst).mkdir(parents=True))
        monkeypatch.setattr(_mod.subprocess, "Popen", lambda *a, **k: object())
        monkeypatch.setattr(_mod, "_is_opcua_ready", lambda url, timeout_s=10.0: True)
        monkeypatch.setattr(_mod, "_simulator_tmp_dir", lambda port: tmp_path / f"sim_{port}")

        proc = _mod._launch_simulator_on_port(41111, str(exe))
        try:
            assert proc is not None
            assert _mod.os.environ["OPCUA_SERVER_URL"] == "opc.tcp://localhost:41111"
            assert _mod.os.environ["OPCUA_CAPABILITIES_FILE"].endswith("simulator.sut.yaml")
        finally:
            setattr(_mod, "_server_tmp_dir", None)

    def test_existing_capabilities_selection_is_never_overwritten(self, monkeypatch):
        self._reset_env(monkeypatch)
        monkeypatch.setenv("OPCUA_CAPABILITIES_FILE", "my_controller.sut.yaml")
        monkeypatch.setattr(_mod, "_is_port_reachable", lambda host, port, timeout=2.0: True)
        monkeypatch.setattr(_mod, "_is_opcua_ready", lambda url, timeout_s=10.0: True)

        _mod._ensure_server()
        assert _mod.os.environ["OPCUA_CAPABILITIES_FILE"] == "my_controller.sut.yaml"

    def test_resolved_endpoint_reaches_the_frozen_plan(self, monkeypatch):
        """with_resolved_endpoint must receive a real URL, never an empty string."""
        from helpers.runner_plan import RunPlan, with_resolved_endpoint
        from helpers.target_server_cu_config import build_default_profile

        self._reset_env(monkeypatch)
        monkeypatch.setattr(_mod, "_is_port_reachable", lambda host, port, timeout=2.0: True)
        monkeypatch.setattr(_mod, "_is_opcua_ready", lambda url, timeout_s=10.0: True)
        _mod._ensure_server()

        plan = RunPlan(
            run_phase1=False,
            run_target=True,
            preflight_only=False,
            profile=build_default_profile(),
            manifest=None,
            profile_requested=True,
            used_deprecated_profile_flag=False,
            target_evidence_mode=True,
            endpoint="",
            endpoint_source="unset",
            launch_simulator=True,
            capabilities_file=None,
            capabilities_source="unset",
            tool_product_instance_uri=None,
            joining_process_id=None,
            joining_process_origin_id=None,
            mode="automated",
            scoring_mode=None,
            output_dir=None,
            interactive_prompts=False,
            skip_spec_tests=False,
            spec_tests_timeout=600,
            verbose=False,
            pytest_args=[],
        )
        resolved = with_resolved_endpoint(plan, _mod.os.environ.get("OPCUA_SERVER_URL", ""))
        assert resolved.endpoint == f"opc.tcp://localhost:{_mod._OPCUA_SERVER_PORT}"
        assert resolved.profile is not None
        assert resolved.profile.target.endpoint == resolved.endpoint
