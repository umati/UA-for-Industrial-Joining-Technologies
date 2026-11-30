"""
Unit tests for helpers/target_server_execution.py — the canonical Target Server
CU execution logic used by run_all_tests.py (--profile/--endpoint).

These tests call run_preflight()/run_automated() directly (in-process).
"""

from __future__ import annotations

import json
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from helpers import target_server_execution as tse
from helpers.namespaces import JoiningProcessClassification
from helpers.target_server_cu_config import (
    OUTCOME_BLOCKED,
    OUTCOME_MANUAL_REQUIRED,
    OUTCOME_PASSED,
    build_default_profile,
    build_execution_profile,
)
from helpers.target_server_readiness import PreflightReport, ReadinessOutcome

# ---------------------------------------------------------------------------
# Colour / logging helpers
# ---------------------------------------------------------------------------


class TestColourHelpers:
    def teardown_method(self) -> None:
        tse.configure_colour(False)

    def test_c_is_plain_text_when_colour_disabled(self):
        tse.configure_colour(False)
        assert tse._c(tse._ANSI_RED, "hello") == "hello"

    def test_c_wraps_ansi_when_colour_enabled(self):
        tse.configure_colour(True)
        assert tse._c(tse._ANSI_RED, "hello") == f"{tse._ANSI_RED}hello{tse._ANSI_RESET}"

    def test_format_error_uses_red(self):
        tse.configure_colour(True)
        assert tse.format_error("bad") == f"{tse._ANSI_RED}bad{tse._ANSI_RESET}"

    def test_log_writes_to_stdout(self, capsys):
        tse._log("hello world")
        assert "hello world" in capsys.readouterr().out

    def test_section_and_divider_print_something(self, capsys):
        tse._section("My Section")
        tse._divider()
        out = capsys.readouterr().out
        assert "My Section" in out
        assert "─" in out

    def test_outcome_colour_known_outcome(self):
        assert tse._outcome_colour(OUTCOME_PASSED) == tse._ANSI_GREEN

    def test_outcome_colour_unknown_outcome_is_empty(self):
        assert tse._outcome_colour("not-a-real-outcome") == ""

    def test_print_check_includes_label_and_detail(self, capsys):
        outcome = ReadinessOutcome(outcome=OUTCOME_PASSED, detail="all good", check_name="my_check")
        tse._print_check(outcome)
        out = capsys.readouterr().out
        assert "my_check" in out
        assert "(all good)" in out

    def test_print_check_defaults_label_when_check_name_blank(self):
        buf = StringIO()
        with redirect_stdout(buf):
            tse._print_check(ReadinessOutcome(outcome="passed", check_name="", detail="ok"))
        assert "check" in buf.getvalue()

    def test_format_error(self):
        tse.configure_colour(False)
        assert tse.format_error("test error") == "test error"
        tse.configure_colour(True)
        assert "\033[91m" in tse.format_error("test error")

    def test_configure_colour(self):
        tse.configure_colour(True)
        assert tse._c(tse._ANSI_GREEN, "hello") != "hello"
        tse.configure_colour(False)
        assert tse._c(tse._ANSI_GREEN, "hello") == "hello"


class TestExcludedCusAndOverrides:
    def test_excluded_cus_any_returns_empty(self):
        assert tse._excluded_cus_for_result_scope("any") == frozenset()

    def test_apply_runtime_overrides_applies_all_fields(self, tmp_path):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://old:1"},
            }
        )
        caps = tmp_path / "custom.capabilities.yaml"
        caps.write_text("", encoding="utf-8")
        updated = tse.apply_runtime_overrides(
            profile,
            endpoint="opc.tcp://new:2",
            scoring_mode="strict_profile",
            capabilities_file=str(caps),
            tool_product_instance_uri="urn:tool:99",
            joining_process_id="PROG99",
            joining_process_origin_id="ORIGIN99",
        )
        assert updated.target.endpoint == "opc.tcp://new:2"
        assert updated.cu_execution.scoring_mode == "strict_profile"
        assert updated.selection.tool.product_instance_uri == "urn:tool:99"
        assert updated.selection.joining_process.joining_process_id == "PROG99"
        assert updated.selection.joining_process.joining_process_origin_id == "ORIGIN99"
        assert updated.selection.joining_process.match_by == "joining_process_id"

    def test_origin_only_runtime_override_selects_origin_as_match_key(self):
        updated = tse.apply_runtime_overrides(
            build_execution_profile({"schema_version": 1}),
            joining_process_origin_id="ORIGIN-1",
        )

        selector = updated.selection.joining_process
        assert selector.policy == "exact_match"
        assert selector.match_by == "joining_process_origin_id"
        assert selector.joining_process_origin_id == "ORIGIN-1"


class TestBuildSpecTestEnvDirect:
    def test_build_spec_test_env_populates_all_expected_vars(self, tmp_path):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://target:40451"},
                "selection": {
                    "tool": {"product_instance_uri": "urn:tool:123"},
                    "joining_process": {
                        "joining_process_id": "P1",
                        "joining_process_origin_id": "O1",
                    },
                },
                "workflow_execution": {
                    "expected_results": {
                        "classification": "job",
                        "intermediate_classifications": ["batch"],
                    }
                },
            }
        )
        env = tse._build_spec_test_env(profile, base_dir=tmp_path)
        assert env["OPCUA_SERVER_URL"] == "opc.tcp://target:40451"
        assert env["OPCUA_TOOL_PRODUCT_INSTANCE_URI"] == "urn:tool:123"
        assert env["OPCUA_JOINING_PROCESS_ID"] == "P1"
        assert env["OPCUA_JOINING_PROCESS_ORIGIN_ID"] == "O1"
        assert env["OPCUA_TARGET_REQUIRED_RESULT_CLASSIFICATION"] == "4"
        assert "OPCUA_TARGET_EXCLUDED_CUS" in env
        # No manifest -> no claim source is invented for the pytest process.
        assert "OPCUA_CAPABILITIES_FILE" not in env

    def test_build_spec_test_env_with_explicit_existing_caps_file(self, tmp_path):
        caps_file = tmp_path / "my.sut.yaml"
        caps_file.write_text("schema_version: 1", encoding="utf-8")
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://target:40451"},
                "capabilities_file": str(caps_file),
                "workflow_execution": {
                    "expected_results": {
                        "classification": "any",
                    }
                },
            }
        )
        env = tse._build_spec_test_env(profile, base_dir=tmp_path)
        assert env["OPCUA_CAPABILITIES_FILE"] == str(caps_file)
        assert "OPCUA_TARGET_REQUIRED_RESULT_CLASSIFICATION" not in env
        assert "OPCUA_TARGET_EXCLUDED_CUS" not in env


# ---------------------------------------------------------------------------
# Evidence writers
# ---------------------------------------------------------------------------


def _preflight_report(endpoint: str = "opc.tcp://x:1") -> PreflightReport:
    report = PreflightReport(profile_name="P", endpoint=endpoint)
    report.add(ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="c1", detail="fine"))
    return report


class TestEvidenceWriters:
    @pytest.mark.parametrize("sanitize", [True, False])
    def test_artifact_paths_are_sanitized_without_mutating_local_inputs(self, tmp_path, sanitize):
        from dataclasses import replace

        output = tmp_path / "alias-192.0.2.17-40451" / "run"
        profile = build_default_profile(endpoint="opc.tcp://x:1")
        profile = replace(profile, reporting=replace(profile.reporting, sanitize_shared_artifacts=sanitize))
        xml = output / "spec-tests.xml"
        workbook = output / "report.xlsx"
        extra = {"spec_tests": {"junit_xml": str(xml)}, "excel_report": {"path": str(workbook)}}
        report = tse._write_evidence_report(output, profile, _preflight_report(), "automated", "t", extra)
        data = json.loads(report.read_text(encoding="utf-8"))
        assert data["spec_tests"]["junit_xml"] == ("spec-tests.xml" if sanitize else str(xml))
        assert data["excel_report"]["path"] == ("report.xlsx" if sanitize else str(workbook))
        assert extra["spec_tests"]["junit_xml"] == str(xml)
        markdown = tse._write_markdown_summary(
            output, profile, _preflight_report(), "automated", "t", "PASSED", extra
        ).read_text(encoding="utf-8")
        assert (str(output) in markdown) == (not sanitize)

    def test_write_evidence_report_contains_expected_keys(self, tmp_path):
        profile = build_default_profile(endpoint="opc.tcp://x:1")
        path = tse._write_evidence_report(
            tmp_path, profile, _preflight_report(), "preflight_only", "2024-01-01T00:00:00Z"
        )
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["mode"] == "preflight_only"
        assert data["endpoint"] == "opc.tcp://x:1"
        assert "workflow" in data
        assert data["preflight"]["checks"][0]["check_name"] == "c1"

    def test_write_evidence_report_merges_extra_dict(self, tmp_path):
        profile = build_default_profile(endpoint="opc.tcp://x:1")
        path = tse._write_evidence_report(
            tmp_path,
            profile,
            _preflight_report(),
            "automated",
            "t",
            extra={"spec_tests": {"status": "skipped"}},
        )
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["spec_tests"]["status"] == "skipped"

    def test_write_human_summary_contains_outcome_and_profile_name(self, tmp_path):
        profile = build_default_profile(endpoint="opc.tcp://x:1")
        path = tse._write_human_summary(tmp_path, profile, _preflight_report(), "preflight_only", "t", "PASSED")
        text = path.read_text(encoding="utf-8")
        assert "PASSED" in text
        assert profile.profile_name in text

    @staticmethod
    def _write_count_artifacts(tmp_path) -> dict:
        cu_json = tmp_path / "cu-coverage-report.json"
        cu_json.write_text(
            json.dumps(
                {
                    "summary": {"official_cu_count": 2, "extension_cus": []},
                    "by_cu": {"ALPHA": {}, "BETA": {}},
                    "tests": [
                        {
                            "nodeid": "t::a",
                            "cus": ["ALPHA", "BETA"],
                            "outcome": "passed",
                            "reason": "",
                        },
                        {
                            "nodeid": "t::b",
                            "cus": ["BETA"],
                            "outcome": "blocked",
                            "reason": "Skipped: External trigger required",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        junit = tmp_path / "spec-tests.xml"
        junit.write_text(
            '<testsuites><testsuite><testcase classname="t" name="a"/>'
            '<testcase classname="t" name="b"><skipped message="s"/></testcase>'
            '<testcase classname="t" name="unmarked"/></testsuite></testsuites>',
            encoding="utf-8",
        )
        return {
            "spec_tests": {
                "status": "completed",
                "junit_xml": str(junit),
                "cu_coverage_json": str(cu_json),
            }
        }

    def test_write_human_summary_appends_unique_and_per_cu_test_counts(self, tmp_path):
        profile = build_default_profile(endpoint="opc.tcp://x:1")
        extra = self._write_count_artifacts(tmp_path)
        path = tse._write_human_summary(tmp_path, profile, _preflight_report(), "automated", "t", "PASSED", extra)
        text = path.read_text(encoding="utf-8")
        assert "Live tests (unique): total=3 passed=2 failed=0 error=0 skipped=1" in text
        assert "CU-marked tests: total=2 (no CU marker: 1)" in text
        assert "CUs (2 official): exercised=2 skipped_only=0" in text
        assert "CU test links: 3" in text

    def test_write_human_summary_without_count_artifacts_is_unchanged(self, tmp_path):
        profile = build_default_profile(endpoint="opc.tcp://x:1")
        extra = {"spec_tests": {"status": "completed", "junit_xml": None, "cu_coverage_json": None}}
        path = tse._write_human_summary(tmp_path, profile, _preflight_report(), "automated", "t", "PASSED", extra)
        assert "Live tests" not in path.read_text(encoding="utf-8")

    def test_write_markdown_summary_includes_test_counts_section(self, tmp_path):
        profile = build_default_profile(endpoint="opc.tcp://x:1")
        extra = self._write_count_artifacts(tmp_path)
        path = tse._write_markdown_summary(
            tmp_path, profile, _preflight_report(), "automated", "t", "SPEC_TESTS_PASSED", extra
        )
        text = path.read_text(encoding="utf-8")
        assert "## Test Counts" in text
        assert "**Live tests (unique):** 3 — 2 passed" in text
        assert "**CU-marked:** 2 (1 without CU marker)" in text
        assert "<summary><b>Per-CU test counts</b>" in text

    @pytest.mark.parametrize("automated", [False, True])
    def test_structured_overview_matches_json_text_and_markdown_without_corrupting_fence(self, tmp_path, automated):
        from helpers.cu_coverage_report import (
            qualification_disposition,
            render_run_overview,
            run_assessment,
        )

        profile = build_default_profile(endpoint="opc.tcp://x:1")
        extra = self._write_count_artifacts(tmp_path)
        coverage_path = Path(extra["spec_tests"]["cu_coverage_json"])
        coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
        coverage.update(
            execution_mode="automated" if automated else "guided",
            allow_manual_steps=not automated,
            by_cu={
                "BETA": {
                    "claimed": True,
                    "manual_required": True,
                    "compliance": "blocked",
                    "passed": 0,
                    "test_count": 1,
                }
            },
            operator_workflows={
                "outcome": "passed",
                "prompts": 1,
                "confirmed": 1,
                "unconfirmed": 0,
            },
        )
        coverage["tests"][1]["reason_code"] = "physical_event_action_missing"
        coverage_path.write_text(json.dumps(coverage), encoding="utf-8")
        extra["qualification"] = qualification_disposition(coverage)
        extra["assessment"] = run_assessment(coverage, 0)
        extra["exclusion_policy_applied"] = True
        extra["manual_deferred_cus"] = extra["qualification"].get("manual_deferred_cus", [])
        report = tse._write_evidence_report(tmp_path, profile, _preflight_report(), "guided", "t", extra)
        overview = json.loads(report.read_text(encoding="utf-8"))["run_overview"]
        expected = render_run_overview(overview)
        text = tse._write_human_summary(
            tmp_path, profile, _preflight_report(), "guided", "t", "COMPLETED", extra
        ).read_text(encoding="utf-8")
        markdown = tse._write_markdown_summary(
            tmp_path, profile, _preflight_report(), "guided", "t", "COMPLETED", extra
        ).read_text(encoding="utf-8")
        assert all(line in text for line in expected)
        assert "```text\n" + "\n".join(expected) + "\n```" in markdown
        assert "passed=2, failed=0, error=0, skipped=1" in overview["headlines"][0]
        assert overview["gaps"][0]["category"] == "physical_procedure"
        assert ("WITH DEFERRED REQUIREMENTS" in overview["headlines"][1]) is automated

    @pytest.mark.parametrize("contents", [None, "{", "[]"])
    def test_missing_or_malformed_overview_evidence_is_reported_without_claiming_pass(self, tmp_path, caplog, contents):
        coverage = tmp_path / "cu-coverage-report.json"
        if contents is not None:
            coverage.write_text(contents, encoding="utf-8")
        overview = tse._run_overview({"spec_tests": {"cu_coverage_json": str(coverage)}})
        assert "Run overview cannot load CU evidence" in caplog.text
        assert overview["headlines"][0] == "EXECUTION: NOT TESTED"
        assert overview["headlines"][1].startswith("CLAIMED REQUIREMENTS: NOT TESTED")


# ---------------------------------------------------------------------------


class TestGenerateExcelReport:
    def test_fails_when_junit_or_cu_json_missing(self, tmp_path):
        """Missing run-scoped evidence is evidence loss, not a benign skip."""
        profile = build_default_profile(endpoint="opc.tcp://x:1")
        result = tse._generate_excel_report(
            profile, tmp_path, tmp_path / "target-server-cu-report.json", run_result="passed"
        )
        assert result["status"] == tse.EXCEL_STATUS_FAILED
        assert result["reason_code"] == tse.EXCEL_REASON_MISSING_EVIDENCE
        assert result["path"] is None
        assert any("spec-tests.xml" in p for p in result["missing_artifacts"])
        assert any("cu-coverage-report.json" in p for p in result["missing_artifacts"])
        assert tse.is_benign_excel_skip(result) is False

    def test_missing_only_cu_coverage_json_also_fails(self, tmp_path):
        (tmp_path / "spec-tests.xml").write_text("<xml/>", encoding="utf-8")
        profile = build_default_profile(endpoint="opc.tcp://x:1")
        result = tse._generate_excel_report(
            profile, tmp_path, tmp_path / "target-server-cu-report.json", run_result="passed"
        )
        assert result["status"] == tse.EXCEL_STATUS_FAILED
        assert result["missing_artifacts"] == [str(tmp_path / "cu-coverage-report.json")]

    def test_generated_when_subprocess_succeeds(self, tmp_path, monkeypatch):
        (tmp_path / "spec-tests.xml").write_text("<xml/>", encoding="utf-8")
        (tmp_path / "cu-coverage-report.json").write_text("{}", encoding="utf-8")
        profile = build_default_profile(endpoint="opc.tcp://x:1")

        class FakeCompleted:
            returncode = 0
            stdout = ""
            stderr = ""

        monkeypatch.setattr(tse.subprocess, "run", lambda cmd, **kw: FakeCompleted())
        result = tse._generate_excel_report(
            profile,
            tmp_path,
            tmp_path / "target-server-cu-report.json",
            run_result="passed",
            base_dir=tmp_path,
        )
        assert result["status"] == "generated"
        assert result["path"] == str(tmp_path / "report-controller.xlsx")

    def test_failed_when_subprocess_nonzero(self, tmp_path, monkeypatch):
        (tmp_path / "spec-tests.xml").write_text("<xml/>", encoding="utf-8")
        (tmp_path / "cu-coverage-report.json").write_text("{}", encoding="utf-8")
        profile = build_default_profile(endpoint="opc.tcp://x:1")

        class FakeCompleted:
            returncode = 1
            stdout = "boom"
            stderr = ""

        monkeypatch.setattr(tse.subprocess, "run", lambda cmd, **kw: FakeCompleted())
        result = tse._generate_excel_report(
            profile,
            tmp_path,
            tmp_path / "target-server-cu-report.json",
            run_result="failed",
            base_dir=tmp_path,
        )
        assert result["status"] == "failed"
        assert result["reason_code"] == tse.EXCEL_REASON_GENERATOR_ERROR
        assert "boom" in result["reason"]

    def test_includes_capabilities_flag_when_capabilities_file_exists(self, tmp_path, monkeypatch):
        (tmp_path / "spec-tests.xml").write_text("<xml/>", encoding="utf-8")
        (tmp_path / "cu-coverage-report.json").write_text("{}", encoding="utf-8")
        caps = tmp_path / "caps.yaml"
        caps.write_text("schema_version: 1\n", encoding="utf-8")
        from dataclasses import replace

        profile = replace(build_default_profile(endpoint="opc.tcp://x:1"), capabilities_file=str(caps))

        captured_cmd = {}

        class FakeCompleted:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(cmd, **kw):
            captured_cmd["cmd"] = cmd
            return FakeCompleted()

        monkeypatch.setattr(tse.subprocess, "run", fake_run)
        tse._generate_excel_report(
            profile,
            tmp_path,
            tmp_path / "target-server-cu-report.json",
            run_result="passed",
            base_dir=tmp_path,
        )
        assert "--capabilities" in captured_cmd["cmd"]


# ---------------------------------------------------------------------------
# _find_venv_python
# ---------------------------------------------------------------------------


class TestFindVenvPython:
    def test_falls_back_to_current_interpreter_when_no_venv(self, tmp_path):
        assert tse._find_venv_python(tmp_path) == sys.executable

    def test_finds_venv_test_python(self, tmp_path):
        scripts_dir = tmp_path / ".venv_test" / ("Scripts" if tse.os.name == "nt" else "bin")
        scripts_dir.mkdir(parents=True)
        py_name = "python.exe" if tse.os.name == "nt" else "python"
        (scripts_dir / py_name).write_text("", encoding="utf-8")
        assert tse._find_venv_python(tmp_path) == str(scripts_dir / py_name)

    def test_finds_venv_posix_and_windows_paths(self, tmp_path):
        original_name = tse.os.name
        try:
            for venv_name in (".venv_test", ".venv"):
                test_dir = tmp_path / venv_name
                for sub, py_name, os_name in [
                    ("Scripts", "python.exe", "nt"),
                    ("bin", "python", "posix"),
                ]:
                    py_dir = test_dir / sub
                    py_dir.mkdir(parents=True, exist_ok=True)
                    target = py_dir / py_name
                    target.write_text("", encoding="utf-8")
                    tse.os.name = os_name
                    assert tse._find_venv_python(tmp_path) == str(target)
                    target.unlink()
        finally:
            tse.os.name = original_name


# ---------------------------------------------------------------------------
# run_preflight — direct in-process calls
# ---------------------------------------------------------------------------


class TestRunPreflightDirect:
    def test_placeholder_endpoint_is_blocking_and_writes_evidence(self, tmp_path):
        profile = build_default_profile(endpoint="")
        rc = tse.run_preflight(profile, tmp_path)
        assert rc == 1
        assert (tmp_path / "target-server-cu-report.json").exists()
        assert (tmp_path / "target-server-cu-summary.txt").exists()
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert report["mode"] == "preflight_only"

    def test_all_checks_pass_returns_zero(self, tmp_path, monkeypatch):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable-host:1"},
                "triggers": {"result": {"mode": "simulate_methods"}},
            }
        )
        monkeypatch.setattr(
            tse,
            "check_endpoint_reachable",
            lambda endpoint, **kw: ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="endpoint_reachable"),
        )
        rc = tse.run_preflight(profile, tmp_path)
        assert rc == 0
        summary = (tmp_path / "target-server-cu-summary.txt").read_text(encoding="utf-8")
        assert "PASSED" in summary

    def test_exact_selector_is_checked_against_live_process_list(self, tmp_path, monkeypatch):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable-host:1"},
                "triggers": {"result": {"mode": "simulate_methods"}},
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "process-1",
                    }
                },
            }
        )
        monkeypatch.setattr(
            tse,
            "check_endpoint_reachable",
            lambda endpoint, **kw: ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="endpoint_reachable"),
        )

        async def discover(*args, **kwargs):
            return {
                "processes": [
                    {"id": "process-1", "origin_id": "origin-1", "selection_name": "Program_1"},
                    {"id": "process-2", "origin_id": "origin-2", "selection_name": "Program_2"},
                ]
            }

        monkeypatch.setattr(tse, "async_discover_target_server", discover)
        assert tse.run_preflight(profile, tmp_path) == 0
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        checks = report["preflight"]["checks"]
        assert any(
            check["check_name"].startswith("live_selector:") and check["outcome"] == OUTCOME_PASSED for check in checks
        )

    @pytest.mark.parametrize(
        ("tool_uri", "discovery_error"),
        [
            ("uri:tool-2", None),
            ("", "Automatic discovery is ambiguous with two Tools"),
            ("uri:missing", "Configured Tool does not match an advertised Tool"),
        ],
    )
    def test_selector_preflight_preserves_tool_binding(self, monkeypatch, tool_uri, discovery_error):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://not-contacted:40451"},
                "selection": {
                    "tool": {"product_instance_uri": tool_uri},
                    "joining_process": {"policy": "exact_match", "joining_process_id": "process-1"},
                },
            }
        )
        discover = AsyncMock(
            return_value={"error": discovery_error} if discovery_error else {"processes": [{"id": "process-1"}]}
        )
        monkeypatch.setattr(tse, "async_discover_target_server", discover)
        report = PreflightReport(profile_name="Configured Tool", endpoint=profile.target.endpoint)

        tse._add_live_process_selector_checks(profile, report)

        discover.assert_awaited_once()
        assert discover.call_args.kwargs["expected_tool_uri"] == (tool_uri or None)
        assert report.checks
        assert all(check.outcome == (OUTCOME_BLOCKED if discovery_error else OUTCOME_PASSED) for check in report.checks)

    def test_live_selector_mismatch_blocks_preflight(self, tmp_path, monkeypatch, capsys):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable-host:1"},
                "triggers": {"result": {"mode": "simulate_methods"}},
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "stale-id",
                    },
                },
            },
            source_path=str(tmp_path / "controller.sut.yaml"),
        )
        monkeypatch.setattr(
            tse,
            "check_endpoint_reachable",
            lambda endpoint, **kw: ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="endpoint_reachable"),
        )

        async def discover(*args, **kwargs):
            return {"processes": [{"id": "current-id"}]}

        monkeypatch.setattr(tse, "async_discover_target_server", discover)
        assert tse.run_preflight(profile, tmp_path) == 1
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert any(
            check["check_name"].startswith("live_selector:") and check["outcome"] == OUTCOME_BLOCKED
            for check in report["preflight"]["checks"]
        )
        output = capsys.readouterr().out
        assert "controller.sut.yaml" in output
        assert "workflows.process_selector.joining_process_id" in output
        assert "refresh-profile --profile" in output
        for suffix in ("txt", "md"):
            summary = (tmp_path / f"target-server-cu-summary.{suffix}").read_text(encoding="utf-8")
            assert "refresh-profile --profile" in summary
            assert "--preflight-only" in summary

    def test_selector_preflight_discovery_failure_blocks_without_running_tests(self, tmp_path, monkeypatch):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable-host:1"},
                "triggers": {"result": {"mode": "simulate_methods"}},
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "process-1",
                    }
                },
            }
        )
        monkeypatch.setattr(
            tse,
            "check_endpoint_reachable",
            lambda endpoint, **kw: ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="endpoint_reachable"),
        )

        async def discover(*args, **kwargs):
            raise RuntimeError("secure session rejected")

        monkeypatch.setattr(tse, "async_discover_target_server", discover)
        assert tse.run_preflight(profile, tmp_path) == 1
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert any(
            check["check_name"] == "live_process_selector_discovery" and check["outcome"] == OUTCOME_BLOCKED
            for check in report["preflight"]["checks"]
        )

    @staticmethod
    def _exact_selector_raw(result_mode: str = "simulate_methods") -> dict:
        return {
            "schema_version": 1,
            "target": {"endpoint": "opc.tcp://reachable-host:1"},
            "triggers": {"result": {"mode": result_mode}},
            "selection": {"joining_process": {"policy": "exact_match", "joining_process_id": "process-1"}},
        }

    def test_selector_preflight_uses_manifest_security_and_interactive_prompt(self, tmp_path, monkeypatch):
        import builtins
        import getpass

        from helpers import connection_security as cs

        manifest = tmp_path / "controller.sut.yaml"
        manifest.write_text("schema_version: 1\n", encoding="utf-8")
        profile = build_execution_profile(self._exact_selector_raw(), source_path=str(manifest))
        manifest_security = cs.ConnectionSecurity(endpoint="opc.tcp://reachable-host:1", username="")
        monkeypatch.setattr(cs, "connection_security_from_manifest_path", lambda path: manifest_security)
        monkeypatch.setattr(builtins, "input", lambda prompt="": "operator")
        monkeypatch.setattr(getpass, "getpass", lambda prompt="": "s3cret")
        seen: dict = {}

        async def discover(endpoint, *, timeout, security, prompt, expected_tool_uri=None):
            seen["security"] = security
            seen["credentials"] = prompt(security)
            return {"processes": [{"id": "process-1"}]}

        monkeypatch.setattr(tse, "async_discover_target_server", discover)
        report = PreflightReport(profile_name="P", endpoint="opc.tcp://reachable-host:1")
        tse._add_live_process_selector_checks(profile, report, interactive_prompts=True)

        assert seen["security"] is manifest_security
        assert seen["credentials"].username == "operator"
        assert seen["credentials"].password == "s3cret"
        assert any(
            check.check_name.startswith("live_selector:") and check.outcome == OUTCOME_PASSED for check in report.checks
        )

    def test_selector_preflight_discovery_error_payload_blocks(self, tmp_path, monkeypatch):
        profile = build_execution_profile(self._exact_selector_raw())

        async def discover(*args, **kwargs):
            return {"error": "BadUserAccessDenied"}

        monkeypatch.setattr(tse, "async_discover_target_server", discover)
        report = PreflightReport(profile_name="P", endpoint="opc.tcp://reachable-host:1")
        tse._add_live_process_selector_checks(profile, report)

        assert [check.check_name for check in report.checks] == ["live_process_selector_discovery"]
        assert report.checks[0].outcome == OUTCOME_BLOCKED
        assert "BadUserAccessDenied" in report.checks[0].detail

    def test_automated_run_continues_independent_tests_but_never_passes_stale_selector(self, tmp_path, monkeypatch):
        raw = self._exact_selector_raw("start_selected_joining")
        raw["cu_execution"] = {
            "state_changing_methods": {"allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"]}
        }
        profile = build_execution_profile(raw)
        monkeypatch.setattr(
            tse,
            "check_endpoint_reachable",
            lambda endpoint, **kw: ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="endpoint_reachable"),
        )

        async def discover(*args, **kwargs):
            return {"processes": [{"id": "current-id"}]}

        calls = []

        def run_independent(*args, **kwargs):
            calls.append(True)
            return 0, {"status": "completed"}

        monkeypatch.setattr(tse, "async_discover_target_server", discover)
        monkeypatch.setattr(tse, "run_live_spec_tests", run_independent)
        monkeypatch.setattr(
            tse,
            "_capture_model_inventory",
            lambda *_: {"status": "completed", "server_node_count": 1, "warning_count": 0},
        )
        assert tse.run_automated(profile, tmp_path, base_dir=tmp_path, excel_mode="never") == 6
        assert calls == [True]
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        blocked = [c["check_name"] for c in report["preflight"]["checks"] if c["outcome"] == OUTCOME_BLOCKED]
        assert blocked and all(name.startswith("live_selector:") for name in blocked)
        for suffix in ("txt", "md"):
            summary = (tmp_path / f"target-server-cu-summary.{suffix}").read_text(encoding="utf-8")
            assert "INCOMPLETE" in summary
            assert "workflows.process_selector.joining_process_id" in summary
            assert "--preflight-only" in summary

    def test_manual_required_is_non_blocking(self, tmp_path, monkeypatch):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable-host:1"},
                "triggers": {"result": {"mode": "manual_trigger"}},
            }
        )
        monkeypatch.setattr(
            tse,
            "check_endpoint_reachable",
            lambda endpoint, **kw: ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="endpoint_reachable"),
        )
        rc = tse.run_preflight(profile, tmp_path)
        assert rc == 0
        summary = (tmp_path / "target-server-cu-summary.txt").read_text(encoding="utf-8")
        assert "MANUAL" in summary or "manual" in summary


# ---------------------------------------------------------------------------
# run_automated — direct in-process calls
# ---------------------------------------------------------------------------


class TestOperatorControlledRunAdmission:
    @staticmethod
    def profile():
        return build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://offline-target:4840"},
                "selection": {"tool": {"product_instance_uri": "tool"}},
                "triggers": {"result": {"mode": "start_selected_joining"}},
                "cu_execution": {
                    "state_changing_methods": {"allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"]}
                },
            }
        )

    @pytest.mark.parametrize("problem", ["unfinished", "corrupt", "multiple"])
    @pytest.mark.parametrize("preflight_only", [True, False])
    def test_old_records_do_not_block_new_run_or_change_evidence(self, problem, preflight_only, tmp_path, monkeypatch):
        directory = tmp_path / ".process-state"
        directory.mkdir()
        path = directory / "legacy.json"
        path.write_text(
            '{"tool_piu":"tool","unfinished":true,"cause":"original timeout","detail":"prior operation 2"}',
            encoding="utf-8",
        )
        if problem == "corrupt":
            path.write_text("{unreadable", encoding="utf-8")
        elif problem == "multiple":
            (directory / "other.json").write_bytes(path.read_bytes())
        before = {p.name: p.read_bytes() for p in directory.iterdir()}
        monkeypatch.setenv("IJT_PROCESS_STATE_DIRECTORY", str(directory))
        network = MagicMock(return_value=ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="endpoint_reachable"))
        workloads = MagicMock(return_value=(0, {"status": "completed", "qualification": {"outcome": "passed"}}))
        inventory = MagicMock(return_value={"status": "completed", "server_node_count": 1, "warning_count": 0})
        monkeypatch.setattr(tse, "check_endpoint_reachable", network)
        monkeypatch.setattr(tse, "run_live_spec_tests", workloads)
        monkeypatch.setattr(tse, "_capture_model_inventory", inventory)
        monkeypatch.setattr(tse, "_add_live_process_selector_checks", lambda *a, **kw: None)
        output = tmp_path / "report"
        if preflight_only:
            assert tse.run_preflight(self.profile(), output) == 0
            workloads.assert_not_called()
            inventory.assert_not_called()
        else:
            assert tse.run_automated(self.profile(), output, excel_mode="never") == 0
            workloads.assert_called_once()
            inventory.assert_called_once()
        network.assert_called_once()
        report = json.loads((output / "target-server-cu-report.json").read_text())
        assert report["preflight"]["all_passed"] is True
        assert all(check["check_name"] != "retained_process_state" for check in report["preflight"]["checks"])
        assert before == {p.name: p.read_bytes() for p in directory.iterdir()}


class TestRunAutomatedDirect:
    @pytest.mark.parametrize("unreviewed", [[], ["future_cu"]])
    def test_incomplete_run_generates_real_inconclusive_workbook(self, tmp_path, monkeypatch, unreviewed):
        import openpyxl

        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile()

        def incomplete(*args, **kwargs):
            (tmp_path / "spec-tests.xml").write_text(
                '<testsuite><testcase name="passed" /></testsuite>', encoding="utf-8"
            )
            (tmp_path / "cu-coverage-report.json").write_text(
                json.dumps(
                    {
                        "by_cu": {
                            "job_result": {
                                "claimed": True,
                                "compliance": "untested",
                                "passed": 0,
                                "untested": 1,
                                "scope_excluded": True,
                            }
                        },
                        "supported_cus": ["job_result"],
                    }
                ),
                encoding="utf-8",
            )
            return 6, {
                "status": "completed",
                "qualification": {
                    "outcome": "incomplete",
                    "scope_excluded_claimed_cus": ["job_result"],
                    "unreviewed_cus": unreviewed,
                },
            }

        monkeypatch.setattr(tse, "run_live_spec_tests", incomplete)
        assert tse.run_automated(profile, tmp_path, excel_mode="always") == 6
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert report["qualification"]["outcome"] == "incomplete"
        assert report["excel_report"]["status"] == tse.EXCEL_STATUS_GENERATED
        workbook = openpyxl.load_workbook(tmp_path / report["excel_report"]["path"])
        try:
            assert "Inconclusive" in workbook["Conformance Overview"]["A1"].value
            if unreviewed:
                assert "future_cu" in workbook["Conformance Overview"]["A4"].value
        finally:
            workbook.close()
        for extension in ("txt", "md"):
            summary = (tmp_path / f"target-server-cu-summary.{extension}").read_text(encoding="utf-8")
            assert "job_result" in summary and "INCOMPLETE" in summary
            if unreviewed:
                assert "future_cu" in summary and "new tests disabled" in summary

    def test_failed_qualification_overrides_zero_subprocess_exit(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        monkeypatch.setattr(
            tse,
            "run_live_spec_tests",
            lambda *a, **kw: (
                0,
                {"status": "completed", "qualification": {"outcome": "failed"}},
            ),
        )
        assert tse.run_automated(self._reachable_profile(), tmp_path, excel_mode="never") == 1

    def test_blocked_workflow_keeps_successful_independent_tests_incomplete(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        report = PreflightReport()
        report.add(
            ReadinessOutcome(
                outcome=OUTCOME_BLOCKED,
                check_name="live_selector:selection.joining_processes.job",
                detail="Configured Job is unavailable",
            )
        )
        monkeypatch.setattr(tse, "run_config_preflight", lambda *args, **kwargs: report)
        monkeypatch.setattr(
            tse,
            "run_live_spec_tests",
            lambda *args, **kwargs: (
                0,
                {"status": "completed", "qualification": {"outcome": "passed"}},
            ),
        )
        rc = tse.run_automated(self._reachable_profile(), tmp_path, excel_mode="never")
        payload = json.loads((tmp_path / "target-server-cu-report.json").read_text())
        assert rc == tse.INCOMPLETE_EXIT_CODE
        assert payload["assessment"]["execution_health"] == "passed"
        assert payload["qualification"]["outcome"] == "incomplete"
        assert payload["qualification"]["blocked_workflows"] == ["live_selector:selection.joining_processes.job"]

    def test_failed_qualification_does_not_overwrite_successful_execution_assessment(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        assessment = {
            "execution_health": "passed",
            "requirement_qualification": "failed",
            "scope_completeness": "complete",
        }
        monkeypatch.setattr(
            tse,
            "run_live_spec_tests",
            lambda *a, **kw: (
                1,
                {
                    "status": "completed",
                    "qualification": {"outcome": "failed"},
                    "assessment": assessment,
                },
            ),
        )
        assert tse.run_automated(self._reachable_profile(), tmp_path, excel_mode="never") == 1
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert report["assessment"] == assessment
        for extension in ("txt", "md"):
            summary = (tmp_path / f"target-server-cu-summary.{extension}").read_text(encoding="utf-8")
            assert "execution_health" in summary or "Execution health" in summary

    def test_aborted_spec_run_retains_reports_and_interrupt_exit_code(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)

        def interrupted(_profile, output_dir, **kwargs):
            junit = output_dir / "spec-tests.xml"
            coverage = output_dir / "cu-coverage-report.json"
            junit.write_text("<testsuite/>", encoding="utf-8")
            coverage.write_text("{}", encoding="utf-8")
            return 2, {
                "status": "aborted",
                "outcome": "incomplete",
                "exit_code": 2,
                "junit_xml": str(junit),
                "cu_coverage_json": str(coverage),
                "qualification": {"outcome": "incomplete", "issues": ["Interrupted"]},
                "assessment": {
                    "execution_health": "failed",
                    "requirement_qualification": "incomplete",
                    "scope_completeness": "incomplete",
                },
            }

        monkeypatch.setattr(tse, "run_live_spec_tests", interrupted)

        rc = tse.run_automated(self._reachable_profile(), tmp_path, excel_mode="never")

        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert rc == 2
        assert report["spec_tests"]["status"] == "aborted"
        assert report["qualification"]["outcome"] == "incomplete"
        assert (tmp_path / "spec-tests.xml").is_file()
        assert (tmp_path / "cu-coverage-report.json").is_file()
        assert "SPEC_TESTS_ABORTED" in (tmp_path / "target-server-cu-summary.md").read_text(encoding="utf-8")

    def _reachable_profile(self, *, trigger_mode: str = "simulate_methods") -> object:
        return build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable-host:1"},
                "triggers": {"result": {"mode": trigger_mode}},
            }
        )

    def _mock_reachable(self, monkeypatch) -> None:
        monkeypatch.setattr(
            tse,
            "check_endpoint_reachable",
            lambda endpoint, **kw: ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="endpoint_reachable"),
        )
        monkeypatch.setattr(
            tse,
            "_capture_model_inventory",
            lambda profile, output_dir: {
                "status": "completed",
                "path": str(output_dir / "model-inventory.json"),
                "server_node_count": 1,
                "warning_count": 0,
            },
        )

    def test_blocking_endpoint_returns_1_without_spec_tests_key(self, tmp_path):
        profile = build_default_profile(endpoint="")
        rc = tse.run_automated(profile, tmp_path, base_dir=tmp_path)
        assert rc == 1
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert "spec_tests" not in report

    def test_skip_spec_tests_is_classification_only(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile()
        rc = tse.run_automated(profile, tmp_path, skip_spec_tests=True, base_dir=tmp_path)
        assert rc == 6
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert "spec_tests" not in report
        assert "cu_classification" in report
        assert report["qualification"]["outcome"] == "not_tested"

    def test_missing_spec_dir_is_not_tested_and_never_passes(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile()
        # base_dir has no specification_tests/ directory -> run_live_spec_tests skips
        rc = tse.run_automated(profile, tmp_path, base_dir=tmp_path)
        assert rc == 6
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert report["spec_tests"]["status"] == "skipped"
        assert report["spec_tests"]["reason"] == "spec_dir_not_found"
        assert report["qualification"]["outcome"] == "not_tested"

    def test_completed_spec_run_logs_unique_and_cu_test_counts(self, tmp_path, monkeypatch, capsys):
        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile()
        extra = TestEvidenceWriters._write_count_artifacts(tmp_path)
        extra["spec_tests"]["qualification"] = {"outcome": "passed"}
        monkeypatch.setattr(tse, "run_live_spec_tests", lambda *a, **kw: (0, dict(extra["spec_tests"])))
        monkeypatch.setattr(
            tse,
            "_generate_excel_report",
            lambda *a, **kw: {
                "status": tse.EXCEL_STATUS_GENERATED,
                "path": str(tmp_path / "report.xlsx"),
            },
        )
        rc = tse.run_automated(profile, tmp_path, base_dir=tmp_path)
        assert rc == 0
        out = capsys.readouterr().out
        assert "Test counts (each test counted once; CU rows overlap):" in out
        assert "Live tests (unique): total=3 passed=2" in out
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert "test_counts" not in report  # evidence JSON schema unchanged

    def test_manual_checks_automated_mode_warns_and_continues(self, tmp_path, monkeypatch, capsys):
        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile(trigger_mode="manual_trigger")
        rc = tse.run_automated(profile, tmp_path, mode="automated", base_dir=tmp_path)
        assert rc == 6
        assert "manual action" in capsys.readouterr().out.lower()

    def test_guided_manual_trigger_does_not_require_a_ready_enter(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile(trigger_mode="manual_trigger")
        monkeypatch.setattr(
            "builtins.input",
            lambda *_: pytest.fail("The per-operation trigger prompt replaces the pre-run ready prompt."),
        )

        rc = tse.run_automated(
            profile,
            tmp_path,
            mode="guided",
            interactive_prompts=True,
            base_dir=tmp_path,
        )

        assert rc == 6

    def test_guided_mode_interactive_prompt_confirmed(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile()
        report = PreflightReport()
        report.add(
            ReadinessOutcome(
                outcome=OUTCOME_MANUAL_REQUIRED,
                reason_code="independent_manual_action",
                check_name="independent_manual_action",
                detail="Complete an unrelated operator action.",
            )
        )
        monkeypatch.setattr(tse, "run_config_preflight", lambda *args, **kwargs: report)
        prompts: list[str] = []

        def confirm(prompt: str) -> str:
            prompts.append(prompt)
            return ""

        monkeypatch.setattr("builtins.input", confirm)
        rc = tse.run_automated(profile, tmp_path, mode="guided", interactive_prompts=True, base_dir=tmp_path)
        assert rc == 6
        assert prompts == ["  Press Enter when ready to continue... "]

    def test_guided_mode_interactive_prompt_interrupted(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile()
        report = PreflightReport()
        report.add(
            ReadinessOutcome(
                outcome=OUTCOME_MANUAL_REQUIRED,
                reason_code="independent_manual_action",
                check_name="independent_manual_action",
                detail="Complete an unrelated operator action.",
            )
        )
        monkeypatch.setattr(tse, "run_config_preflight", lambda *args, **kwargs: report)

        def _raise_eof(*_a, **_kw):
            raise EOFError

        monkeypatch.setattr("builtins.input", _raise_eof)
        rc = tse.run_automated(profile, tmp_path, mode="guided", interactive_prompts=True, base_dir=tmp_path)
        assert rc == 1

    def test_completed_spec_run_generates_excel_report(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile()

        def fake_run_live_spec_tests(profile, output_dir, **kwargs):
            (output_dir / "spec-tests.xml").write_text("<xml/>", encoding="utf-8")
            (output_dir / "cu-coverage-report.json").write_text("{}", encoding="utf-8")
            return 0, {
                "status": "completed",
                "outcome": "passed",
                "exit_code": 0,
                "qualification": {"outcome": "passed"},
            }

        monkeypatch.setattr(tse, "run_live_spec_tests", fake_run_live_spec_tests)
        monkeypatch.setattr(
            tse,
            "_generate_excel_report",
            lambda *a, **kw: {
                "status": "generated",
                "reason": "",
                "path": str(tmp_path / "report-controller.xlsx"),
            },
        )
        rc = tse.run_automated(profile, tmp_path, base_dir=tmp_path)
        assert rc == 0
        report = json.loads((tmp_path / "target-server-cu-report.json").read_text(encoding="utf-8"))
        assert report["excel_report"]["status"] == "generated"

    def test_completed_spec_run_with_failing_excel_report_fails_the_run(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile()

        def fake_run_live_spec_tests(profile, output_dir, **kwargs):
            (output_dir / "spec-tests.xml").write_text("<xml/>", encoding="utf-8")
            (output_dir / "cu-coverage-report.json").write_text("{}", encoding="utf-8")
            return 0, {
                "status": "completed",
                "outcome": "passed",
                "exit_code": 0,
                "qualification": {"outcome": "passed"},
            }

        monkeypatch.setattr(tse, "run_live_spec_tests", fake_run_live_spec_tests)
        monkeypatch.setattr(
            tse,
            "_generate_excel_report",
            lambda *a, **kw: {"status": "failed", "reason": "generator crashed", "path": None},
        )
        rc = tse.run_automated(profile, tmp_path, base_dir=tmp_path)
        assert rc == 1

    def test_failed_spec_run_fails_the_overall_run(self, tmp_path, monkeypatch):
        self._mock_reachable(monkeypatch)
        profile = self._reachable_profile()

        def fake_run_live_spec_tests(profile, output_dir, **kwargs):
            return 1, {"status": "completed", "outcome": "failed", "exit_code": 1}

        monkeypatch.setattr(tse, "run_live_spec_tests", fake_run_live_spec_tests)
        rc = tse.run_automated(profile, tmp_path, base_dir=tmp_path)
        assert rc == 1

    def test_automated_run_without_endpoint_logs_classification_only(self, tmp_path, monkeypatch):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": ""},
            }
        )
        object.__setattr__(profile.target, "endpoint", "")
        report = tse.PreflightReport()
        report.add(tse.ReadinessOutcome(outcome="passed", check_name="mock"))
        monkeypatch.setattr(tse, "run_config_preflight", lambda *a, **kw: report)
        monkeypatch.setattr(
            tse,
            "check_endpoint_reachable",
            lambda *a, **kw: tse.ReadinessOutcome(outcome="passed", check_name="tcp"),
        )
        rc = tse.run_automated(profile, tmp_path, base_dir=tmp_path, skip_spec_tests=False)
        assert rc == 6


# ---------------------------------------------------------------------------
# run_live_spec_tests — direct exception & timeout coverage
# ---------------------------------------------------------------------------


class TestRunLiveSpecTestsDirectExceptions:
    @pytest.mark.parametrize("isolated", [False, True])
    def test_live_command_retains_unbuffered_output_and_uses_lease_holder_when_isolated(
        self, tmp_path, monkeypatch, isolated
    ):
        profile = build_execution_profile({"schema_version": 1, "target": {"endpoint": "opc.tcp://offline:4840"}})
        (tmp_path / "specification_tests").mkdir()
        monkeypatch.setattr(tse, "_find_venv_python", lambda _base_dir: "python")
        if isolated:
            monkeypatch.setenv("IJT_RUN_LEASES", '["campaign.lock"]')
        else:
            monkeypatch.delenv("IJT_RUN_LEASES", raising=False)
        observed = {}

        def fake_popen(command, **kwargs):
            observed["command"] = command
            observed["env"] = kwargs["env"]
            process = MagicMock()
            process.wait.return_value = 1
            return process

        monkeypatch.setattr(tse.subprocess, "Popen", fake_popen)
        rc, _ = tse.run_live_spec_tests(profile, tmp_path, base_dir=tmp_path)
        assert rc == 1
        command = observed["command"]
        assert command[:2] == ["python", "-u"]
        assert str(tmp_path / "specification_tests") in command
        assert command[-2:] == ["-m", "not simulation"]
        if isolated:
            assert command[2] == "-B"
            assert Path(command[3]) == Path(__file__).resolve().parents[5] / "scripts" / "leased_process.py"
            assert observed["env"]["IJT_RUN_LEASES"] == '["campaign.lock"]'
        else:
            assert command[2:4] == ["-m", "pytest"]

    @staticmethod
    def _mock_process(monkeypatch, *, returncode=0, wait_side_effect=None):
        process = MagicMock()
        if wait_side_effect is None:
            process.wait.return_value = returncode
        else:
            process.wait.side_effect = wait_side_effect
        monkeypatch.setattr(tse.subprocess, "Popen", lambda *args, **kwargs: process)
        return process

    @pytest.mark.parametrize("terminal_error", [None, AttributeError, OSError])
    def test_guided_manual_mode_fails_fast_without_a_tty(self, tmp_path, monkeypatch, terminal_error):
        from dataclasses import replace

        from helpers.sut_manifest import build_preset

        profile = build_preset("manual_trigger").to_execution_profile()
        profile = replace(profile, target=replace(profile.target, endpoint="opc.tcp://reachable:40451"))
        (tmp_path / "specification_tests").mkdir()

        class NonTty(StringIO):
            def isatty(self):
                if terminal_error is not None:
                    raise terminal_error("Terminal unavailable")
                return False

        monkeypatch.setattr(tse.sys, "stdin", NonTty())
        monkeypatch.setattr(tse.sys, "stdout", NonTty())
        monkeypatch.setattr(
            tse.subprocess,
            "Popen",
            lambda *args, **kwargs: pytest.fail("The subprocess must not start without an interactive terminal."),
        )

        rc, metadata = tse.run_live_spec_tests(profile, tmp_path, mode="guided", base_dir=tmp_path)

        assert rc == 1
        assert metadata["reason"] == "interactive_terminal_required"

    @pytest.mark.parametrize(("max_invocations", "expected_timeout"), [(8, 690), (1, 315)])
    @pytest.mark.parametrize("colour,no_colour", [(False, False), (True, False), (True, True)])
    def test_guided_manual_run_uses_live_console_capture_and_scaled_test_timeout(
        self, tmp_path, monkeypatch, max_invocations, expected_timeout, colour, no_colour
    ):
        from dataclasses import replace

        from helpers.sut_manifest import build_preset

        profile = build_preset("manual_trigger").to_execution_profile()
        profile = replace(profile, target=replace(profile.target, endpoint="opc.tcp://reachable:40451"))
        profile = replace(
            profile,
            workflow_execution=replace(profile.workflow_execution, max_start_invocations=max_invocations),
        )
        (tmp_path / "specification_tests").mkdir()

        class TtyStream(StringIO):
            def isatty(self):
                return True

        stdout = TtyStream()
        monkeypatch.setattr(tse.sys, "stdin", TtyStream())
        monkeypatch.setattr(tse.sys, "stdout", stdout)
        monkeypatch.setattr(tse, "_find_venv_python", lambda _base_dir: "python")
        monkeypatch.setattr(tse, "_USE_COLOUR", colour)
        monkeypatch.delenv("FORCE_COLOR", raising=False)
        if no_colour:
            monkeypatch.setenv("NO_COLOR", "1")
        else:
            monkeypatch.delenv("NO_COLOR", raising=False)
        observed = {}

        def fake_popen(command, **kwargs):
            observed["command"] = command
            observed["env"] = kwargs["env"]
            process = MagicMock()

            def wait(*, timeout):
                observed["timeout"] = timeout
                return 1

            process.wait.side_effect = wait
            return process

        monkeypatch.setattr(tse.subprocess, "Popen", fake_popen)

        rc, metadata = tse.run_live_spec_tests(
            profile,
            tmp_path,
            mode="guided",
            timeout_seconds=1000,
            base_dir=tmp_path,
        )

        assert "--capture=tee-sys" in observed["command"]
        assert observed["env"]["IJT_MANUAL_INTERACTIVE"] == "1"
        assert f"--timeout={expected_timeout}" in observed["command"]
        assert observed["timeout"] == 1000
        assert f"Per-test timeout: {expected_timeout}s" in stdout.getvalue()
        assert "Outer suite timeout: 1000s" in stdout.getvalue()
        assert "hard cutoff" in stdout.getvalue()
        assert "Operator result deadline: 60s" in stdout.getvalue()
        if colour and not no_colour:
            assert observed["env"]["FORCE_COLOR"] == "1"
            assert "--color=yes" in observed["command"]
        else:
            assert "FORCE_COLOR" not in observed["env"]
            assert "--color=yes" not in observed["command"]

    @pytest.mark.parametrize("timeout", [False, True])
    def test_raw_execution_status_survives_qualification_failure_but_never_masks_timeout(
        self, tmp_path, monkeypatch, timeout
    ):
        profile = build_execution_profile({"schema_version": 1, "target": {"endpoint": "opc.tcp://offline:4840"}})
        (tmp_path / "specification_tests").mkdir()
        (tmp_path / "cu-coverage-report.json").write_text(
            json.dumps(
                {
                    "raw_pytest_exitstatus": 0,
                    "by_cu": {
                        "intervention_result": {
                            "claimed": True,
                            "compliance": "action_needed",
                            "passed": 1,
                            "test_count": 1,
                            "requirement_outcome": "failed",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        def subprocess_popen(*args, **kwargs):
            process = MagicMock()
            if timeout:
                process.wait.side_effect = [
                    tse.subprocess.TimeoutExpired(cmd=["pytest"], timeout=10),
                    1,
                ]
            else:
                process.wait.return_value = 1
            return process

        monkeypatch.setattr(tse.subprocess, "Popen", subprocess_popen)
        rc, meta = tse.run_live_spec_tests(profile, tmp_path, base_dir=tmp_path)
        assert rc == 1
        assert meta["assessment"]["execution_health"] == ("failed" if timeout else "passed")
        assert meta["assessment"]["requirement_qualification"] == "failed"

    def test_corrupt_coverage_cannot_qualify_successful_subprocess(self, tmp_path, monkeypatch):
        profile = build_execution_profile({"schema_version": 1, "target": {"endpoint": "opc.tcp://offline:4840"}})
        (tmp_path / "specification_tests").mkdir()
        (tmp_path / "cu-coverage-report.json").write_text("{", encoding="utf-8")
        self._mock_process(monkeypatch)
        rc, meta = tse.run_live_spec_tests(profile, tmp_path, base_dir=tmp_path)
        assert rc == 6
        assert meta["qualification"]["outcome"] == "incomplete"
        assert "Unreadable CU coverage" in meta["qualification"]["issues"][0]

    def test_reviewed_manifest_hash_is_bound_to_current_file_bytes(self, tmp_path):
        import hashlib

        manifest = tmp_path / "profile.sut.yaml"
        content = b"schema_version: 1\nname: Reviewed profile\n"
        manifest.write_bytes(content)
        profile = build_execution_profile({"schema_version": 1}, source_path=str(manifest))
        env = tse._build_spec_test_env(profile, base_dir=tmp_path)
        assert env["OPCUA_TARGET_MANIFEST_SHA256"] == hashlib.sha256(content).hexdigest()

    @pytest.mark.parametrize("kill_timeout", [False, True])
    def test_timeout_expired_sets_timeout_metadata(self, tmp_path, monkeypatch, kill_timeout):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable-host:1"},
            }
        )
        spec_dir = tmp_path / "specification_tests"
        spec_dir.mkdir(parents=True, exist_ok=True)

        process = self._mock_process(
            monkeypatch,
            wait_side_effect=[
                tse.subprocess.TimeoutExpired(cmd=["pytest"], timeout=10),
                tse.subprocess.TimeoutExpired(cmd=["pytest"], timeout=5) if kill_timeout else 1,
            ],
        )
        rc, meta = tse.run_live_spec_tests(profile, tmp_path, base_dir=tmp_path)
        assert rc == 1
        assert meta["status"] == "timeout"
        assert meta["outcome"] == "failed"
        process.kill.assert_called_once()

    def test_generic_exception_sets_error_metadata(self, tmp_path, monkeypatch):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable-host:1"},
            }
        )
        spec_dir = tmp_path / "specification_tests"
        spec_dir.mkdir(parents=True, exist_ok=True)

        def _raise_runtime_error(*_a, **_kw):
            raise RuntimeError("Subprocess execution blocked by host policy")

        monkeypatch.setattr(tse.subprocess, "Popen", _raise_runtime_error)
        rc, meta = tse.run_live_spec_tests(profile, tmp_path, base_dir=tmp_path)
        assert rc == 1
        assert meta["status"] == "error"
        assert meta["outcome"] == "failed"
        assert "Subprocess execution blocked" in meta["error"]

    def test_empty_endpoint_skipped(self, tmp_path):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": ""},
            }
        )
        rc, meta = tse.run_live_spec_tests(profile, tmp_path, base_dir=tmp_path)
        assert rc == 0
        assert meta["status"] == "skipped"
        assert meta["reason"] == "endpoint_not_configured"

    def test_normal_subprocess_run_completed(self, tmp_path, monkeypatch):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable:40451"},
            }
        )
        spec_dir = tmp_path / "specification_tests"
        spec_dir.mkdir(parents=True, exist_ok=True)

        (tmp_path / "cu-coverage-report.json").write_text(
            json.dumps({"by_cu": {"single_result": {"claimed": True, "compliance": "supported", "passed": 1}}}),
            encoding="utf-8",
        )
        self._mock_process(monkeypatch)
        rc, meta = tse.run_live_spec_tests(profile, tmp_path, base_dir=tmp_path)
        assert rc == 0
        assert meta["status"] == "completed"
        assert meta["outcome"] == "passed"

    @pytest.mark.parametrize(
        "cleanup",
        ["flush", "timeout", "kill_timeout", "second_interrupt", "second_interrupt_timeout"],
    )
    def test_keyboard_interrupt_waits_for_pytest_report_flush_and_returns_aborted(self, tmp_path, monkeypatch, cleanup):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable:40451"},
            }
        )
        (tmp_path / "specification_tests").mkdir()
        process = MagicMock()
        waits = 0

        def wait(*, timeout):
            nonlocal waits
            waits += 1
            if waits == 1:
                raise KeyboardInterrupt
            if waits == 2:
                assert timeout == 30
                if cleanup in {"timeout", "kill_timeout"}:
                    raise tse.subprocess.TimeoutExpired(cmd=["pytest"], timeout=30)
                if cleanup.startswith("second_interrupt"):
                    raise KeyboardInterrupt
            else:
                assert timeout == 5
                if cleanup in {"kill_timeout", "second_interrupt_timeout"}:
                    raise tse.subprocess.TimeoutExpired(cmd=["pytest"], timeout=5)
            (tmp_path / "spec-tests.xml").write_text("<testsuite/>", encoding="utf-8")
            (tmp_path / "cu-coverage-report.json").write_text("{}", encoding="utf-8")
            return 2

        process.wait.side_effect = wait
        monkeypatch.setattr(tse.subprocess, "Popen", lambda *args, **kwargs: process)

        rc, metadata = tse.run_live_spec_tests(profile, tmp_path, base_dir=tmp_path)

        assert rc == 2
        assert metadata["status"] == "aborted"
        assert metadata["outcome"] == "incomplete"
        assert metadata["qualification"]["outcome"] == "incomplete"
        reports_flushed = cleanup not in {"kill_timeout", "second_interrupt_timeout"}
        assert metadata["junit_xml"] == (str(tmp_path / "spec-tests.xml") if reports_flushed else None)
        assert metadata["cu_coverage_json"] == (str(tmp_path / "cu-coverage-report.json") if reports_flushed else None)
        assert waits == (2 if cleanup == "flush" else 3)
        if cleanup == "flush":
            process.kill.assert_not_called()
        else:
            process.kill.assert_called_once()

    @pytest.mark.skipif(sys.platform != "win32", reason="Verifies Windows child-process report flushing.")
    def test_windows_subprocess_flushes_reports_after_parent_interrupt(self, tmp_path, monkeypatch):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable:40451"},
            }
        )
        (tmp_path / "specification_tests").mkdir()
        script = (
            "import json, os, time\n"
            "from pathlib import Path\n"
            "coverage = Path(os.environ['IJT_CU_COVERAGE_REPORT_FILE'])\n"
            "coverage.write_text(json.dumps({}), encoding='utf-8')\n"
            "(coverage.parent / 'spec-tests.xml').write_text('<testsuite/>', encoding='utf-8')\n"
            "time.sleep(0.1)\n"
        )
        monkeypatch.setattr(
            tse,
            "_build_spec_test_command",
            lambda *args, **kwargs: [sys.executable, "-c", script],
        )
        real_popen = tse.subprocess.Popen

        class InterruptOnFirstWait:
            def __init__(self, *args, **kwargs):
                self.child = real_popen(*args, **kwargs)
                self.interrupted = False

            def wait(self, *, timeout):
                if not self.interrupted:
                    self.interrupted = True
                    raise KeyboardInterrupt
                return self.child.wait(timeout=timeout)

            def kill(self):
                self.child.kill()

        monkeypatch.setattr(tse.subprocess, "Popen", InterruptOnFirstWait)

        rc, metadata = tse.run_live_spec_tests(profile, tmp_path, base_dir=tmp_path)

        assert rc == 2
        assert metadata["status"] == "aborted"
        assert metadata["junit_xml"] == str(tmp_path / "spec-tests.xml")
        assert metadata["cu_coverage_json"] == str(tmp_path / "cu-coverage-report.json")

    def test_pytest_interrupted_exit_code_is_reported_as_aborted(self, tmp_path, monkeypatch):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable:40451"},
            }
        )
        (tmp_path / "specification_tests").mkdir()
        (tmp_path / "cu-coverage-report.json").write_text("{}", encoding="utf-8")
        self._mock_process(monkeypatch, returncode=2)

        rc, metadata = tse.run_live_spec_tests(profile, tmp_path, base_dir=tmp_path)

        assert rc == 2
        assert metadata["status"] == "aborted"
        assert metadata["outcome"] == "incomplete"
        assert metadata["qualification"]["outcome"] == "incomplete"

    def test_apply_runtime_overrides_per_classification(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {"joining_process_id": "Default_1"},
                    "joining_processes": {
                        "job": {"joining_process_id": "Old_Job"},
                    },
                },
            }
        )
        updated = tse.apply_runtime_overrides(
            profile,
            job_joining_process_id="New_Job_1",
            batch_joining_process_id="New_Batch_1",
        )
        assert updated.selection.joining_processes["job"].joining_process_id == "New_Job_1"
        assert updated.selection.joining_processes["batch"].joining_process_id == "New_Batch_1"
        assert updated.selection.joining_processes["job"].match_by == "joining_process_id"

    def test_excluded_cus_with_configured_classifications(self):
        excluded = tse._excluded_cus_for_result_scope(
            "single",
            configured_classifications=("job",),
        )
        assert "job_result" not in excluded

    def test_build_spec_test_env_exports_per_classification_ids(self, tmp_path):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://localhost:40451"},
                "selection": {
                    "joining_processes": {
                        "job": {
                            "joining_process_id": "Job_123",
                            "joining_process_origin_id": "Job_Orig_123",
                        },
                        "batch": {"joining_process_id": "Batch_456"},
                    }
                },
            }
        )
        env = tse._build_spec_test_env(profile, base_dir=tmp_path)
        assert env.get("OPCUA_JOB_JOINING_PROCESS_ID") == "Job_123"
        assert env.get("OPCUA_JOB_JOINING_PROCESS_ORIGIN_ID") == "Job_Orig_123"
        assert env.get("OPCUA_BATCH_JOINING_PROCESS_ID") == "Batch_456"

    def test_write_markdown_summary_generates_file_and_content(self, tmp_path):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "profile_name": "Test Profile",
                "target": {"endpoint": "opc.tcp://localhost:40451"},
            }
        )
        report = PreflightReport(endpoint=profile.target.endpoint)
        report.add(ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="TCP_PORT", detail="Port reachable"))
        md_path = tse._write_markdown_summary(
            tmp_path,
            profile,
            report,
            mode="automated",
            run_start="2026-08-31T12:00:00Z",
            outcome_summary="SPEC_TESTS_PASSED",
            extra={
                "cu_classification": {"structure": 10, "method": 5},
                "spec_tests": {
                    "status": "completed",
                    "outcome": "passed",
                    "exit_code": 0,
                    "elapsed_seconds": 12.5,
                    "junit_xml": "spec-tests.xml",
                },
                "excel_report": {"status": "generated", "path": "report.xlsx"},
            },
        )
        assert md_path.exists()
        content = md_path.read_text(encoding="utf-8")
        assert "# Target Server Conformance Unit Run Summary" in content
        assert "🟢 **PASSED**" in content
        assert "| `TCP_PORT` | ✅ `passed` | Passed | Port reachable |" in content
        assert "- **Preflight Outcome:** `Passed`" in content
        assert "| `structure` | 10 |" in content
        assert "spec-tests.xml" in content
        assert "report.xlsx" in content

    @pytest.mark.asyncio
    async def test_async_discover_target_server_full_flow(self, monkeypatch):
        mock_client = MagicMock()
        mock_client.connect = AsyncMock()
        mock_client.disconnect = AsyncMock()
        mock_client.load_data_type_definitions = AsyncMock()
        mock_client.get_namespace_index = AsyncMock(side_effect=lambda uri: 2 if "IJT" in uri else 1)

        mock_js = MagicMock()
        mock_jpm = MagicMock()
        mock_gjpl = MagicMock()
        mock_gjpl.nodeid = "node:gjpl"

        mock_proc_single = MagicMock(
            JoiningProcessId="Prog_1",
            JoiningProcessOriginId="Prog_Orig_1",
            Name="Program1",
            Classification=JoiningProcessClassification.PROGRAM.value,
            AssociatedEntities=[
                MagicMock(Name="SelectionName", EntityId="ProgIndex_1"),
                MagicMock(Name="SelectionName", EntityId="ProgIndex_2"),
            ],
        )
        mock_proc_job = MagicMock(
            JoiningProcessId="Job_1",
            JoiningProcessOriginId="Job_Orig_1",
            Name="Sequence1",
            Classification=JoiningProcessClassification.JOB.value,
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="SeqIndex_1")],
        )
        mock_proc_batch = MagicMock(
            JoiningProcessId="Batch_1",
            JoiningProcessOriginId="Batch_Orig_1",
            Name="Batch1",
            Classification=JoiningProcessClassification.BATCH.value,
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="BatchIndex_1")],
        )
        mock_jpm.call_method = AsyncMock(return_value=[[mock_proc_single, mock_proc_job, mock_proc_batch]])

        with (
            patch("asyncua.Client", return_value=mock_client),
            patch("helpers.node_discovery.find_joining_system", new=AsyncMock(return_value=mock_js)),
            patch(
                "helpers.node_discovery.read_tool_product_instance_uri",
                new=AsyncMock(return_value="uri:tool1"),
            ),
            patch(
                "helpers.node_discovery.find_child_by_browse_name",
                new=AsyncMock(side_effect=[mock_jpm, mock_gjpl]),
            ),
        ):
            data = await tse.async_discover_target_server("opc.tcp://localhost:40451")

        assert data["endpoint"] == "opc.tcp://localhost:40451"
        assert len(data["tools"]) == 1
        assert data["tools"][0]["product_instance_uri"] == "uri:tool1"
        assert len(data["processes"]) == 3
        assert data["processes"][0]["selection_name"] == "ProgIndex_1"
        assert len(data["processes"][0]["AssociatedEntities"]) == 2
        assert "Prog_1" in data["suggested_yaml"]
        assert "Job_1" in data["suggested_yaml"]
        # Each process is suggested under exactly one canonical classification key.
        assert data["suggested_selection"]["single"]["id"] == "Prog_1"
        assert data["suggested_selection"]["job"]["id"] == "Job_1"
        assert data["suggested_selection"]["batch"]["id"] == "Batch_1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("requested", ["uri:tool2", "", None])
    async def test_refresh_discovery_requires_a_unique_tool_before_catalog_access(self, requested):
        client = MagicMock(
            connect=AsyncMock(),
            disconnect=AsyncMock(),
            get_namespace_index=AsyncMock(return_value=2),
            load_data_type_definitions=AsyncMock(),
        )
        find_child = AsyncMock(side_effect=AssertionError("Must not request a catalog for a missing Tool"))
        with (
            patch("asyncua.Client", return_value=client),
            patch("helpers.node_discovery.find_joining_system", new=AsyncMock(return_value=object())),
            patch(
                "helpers.node_discovery.read_tool_product_instance_uri",
                new=AsyncMock(return_value=""),
            ) as read_tool,
            patch("helpers.node_discovery.find_child_by_browse_name", new=find_child),
        ):
            data = await tse.async_discover_target_server("opc.tcp://not-contacted:40451", expected_tool_uri=requested)
        assert "No unique matching Tool" in data["error"]
        assert read_tool.call_args.kwargs.get("expected_tool_uri") == requested
        find_child.assert_not_called()
        client.disconnect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_async_discover_target_server_no_joining_system(self):
        mock_client = MagicMock()
        mock_client.connect = AsyncMock()
        mock_client.disconnect = AsyncMock()
        mock_client.load_data_type_definitions = AsyncMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)

        with (
            patch("asyncua.Client", return_value=mock_client),
            patch("helpers.node_discovery.find_joining_system", new=AsyncMock(return_value=None)),
        ):
            data = await tse.async_discover_target_server("opc.tcp://localhost:40451")

        assert "error" in data
        assert "JoiningSystem node not found" in data["error"]

    def test_run_discover_target_success(self, monkeypatch):
        async def fake_discover(endpoint, timeout=15.0, *, security=None, prompt=None):
            return {
                "endpoint": endpoint,
                "tools": [{"name": "Tool1", "product_instance_uri": "uri:test"}],
                "processes": [
                    {
                        "id": "P1",
                        "origin_id": "O1",
                        "name": "Program1",
                        "selection_name": "ProgIndex_1",
                        "classification": 1,
                    }
                ],
                "suggested_yaml": "selection:\n  tool:\n    policy: first_ready",
            }

        monkeypatch.setattr(tse, "async_discover_target_server", fake_discover)
        rc = tse.run_discover_target("opc.tcp://localhost:40451")
        assert rc == 0

    def test_run_discover_target_error_in_data(self, monkeypatch):
        async def fake_discover(endpoint, timeout=15.0, *, security=None, prompt=None):
            return {"endpoint": endpoint, "error": "Connection refused"}

        monkeypatch.setattr(tse, "async_discover_target_server", fake_discover)
        rc = tse.run_discover_target("opc.tcp://localhost:40451")
        assert rc == 1

    def test_run_discover_target_exception(self, monkeypatch):
        async def fake_discover(endpoint, timeout=15.0, *, security=None, prompt=None):
            raise RuntimeError("Network down")

        monkeypatch.setattr(tse, "async_discover_target_server", fake_discover)
        rc = tse.run_discover_target("opc.tcp://localhost:40451")
        assert rc == 1


# ---------------------------------------------------------------------------
# Discovery classification mapping (JoiningProcessClassification domain)
# ---------------------------------------------------------------------------


class TestDiscoveryClassificationMapping:
    @pytest.mark.parametrize(
        ("classification", "expected"),
        [
            (JoiningProcessClassification.OTHER.value, ""),
            (JoiningProcessClassification.PROGRAM.value, "single"),
            (JoiningProcessClassification.SYNC.value, "sync"),
            (JoiningProcessClassification.BATCH.value, "batch"),
            (JoiningProcessClassification.JOB.value, "job"),
            (6, ""),
            (7, ""),
        ],
    )
    def test_server_classification_is_authoritative(self, classification, expected):
        process = {"name": "", "selection_name": "", "classification": classification}
        assert tse.classify_discovered_process(process) == expected

    def test_server_classification_wins_over_name_hint(self):
        # Name says "job" but the server reports Batch(4) — metadata wins.
        process = {
            "name": "Job of tightenings",
            "selection_name": "",
            "classification": JoiningProcessClassification.BATCH.value,
        }
        assert tse.classify_discovered_process(process) == "batch"

    def test_explicit_other_classification_does_not_use_name_hint(self):
        process = {
            "name": "Job",
            "selection_name": "",
            "classification": JoiningProcessClassification.OTHER.value,
        }
        assert tse.classify_discovered_process(process) == ""

    def test_name_hint_only_used_when_classification_undefined(self):
        assert tse.classify_discovered_process({"name": "Sequence 1", "selection_name": "", "classification": 0}) == (
            "job"
        )
        assert tse.classify_discovered_process({"name": "Batch 1", "selection_name": "", "classification": 0}) == (
            "batch"
        )
        assert tse.classify_discovered_process({"name": "PSet 12", "selection_name": "", "classification": 0}) == (
            "single"
        )
        assert tse.classify_discovered_process({"name": "Mystery", "selection_name": "", "classification": 0}) == ""

    def test_process_is_never_suggested_under_two_classifications(self):
        processes = [
            {
                "id": "P1",
                "origin_id": "O1",
                "name": "Batch job sequence",
                "selection_name": "",
                "classification": JoiningProcessClassification.BATCH.value,
            },
            {
                "id": "P2",
                "origin_id": "O2",
                "name": "Job",
                "selection_name": "",
                "classification": JoiningProcessClassification.JOB.value,
            },
        ]
        suggestion = tse.suggest_process_selection(processes)
        assert suggestion["batch"]["id"] == "P1"
        assert suggestion["job"]["id"] == "P2"
        assigned_ids = [p["id"] for p in suggestion.values()]
        assert len(assigned_ids) == len(set(assigned_ids))

    def test_suggested_yaml_only_contains_classified_processes(self):
        suggestion = tse.suggest_process_selection(
            [
                {
                    "id": "P1",
                    "origin_id": "O1",
                    "name": "Program",
                    "selection_name": "",
                    "classification": JoiningProcessClassification.PROGRAM.value,
                }
            ]
        )
        yaml_text = tse.render_suggested_selection_yaml("urn:tool:1", suggestion)
        assert "    single:" in yaml_text
        assert "    job:" not in yaml_text
        assert 'product_instance_uri: "urn:tool:1"' in yaml_text

    def test_suggested_yaml_reports_when_nothing_could_be_classified(self):
        yaml_text = tse.render_suggested_selection_yaml("urn:tool:1", {})
        assert "No joining process could be classified" in yaml_text


# ---------------------------------------------------------------------------
# Spec test command construction (quiet/verbose)
# ---------------------------------------------------------------------------


class TestBuildSpecTestCommand:
    def _cmd(self, tmp_path, **kwargs):
        return tse._build_spec_test_command(
            "python", tmp_path / "specification_tests", tmp_path / "spec-tests.xml", **kwargs
        )

    def test_quiet_by_default(self, tmp_path):
        cmd = self._cmd(tmp_path)
        assert "-q" in cmd
        assert "-v" not in cmd

    def test_verbose_flag_switches_to_v(self, tmp_path):
        cmd = self._cmd(tmp_path, verbose=True)
        assert "-v" in cmd
        assert "-q" not in cmd

    def test_python_stays_unbuffered_and_carries_timeout(self, tmp_path):
        cmd = self._cmd(tmp_path, test_timeout_seconds=321)
        assert cmd[:4] == ["python", "-u", "-m", "pytest"]
        assert "--timeout=321" in cmd

    def test_simulation_marker_exclusion_is_optional(self, tmp_path):
        assert "not simulation" in self._cmd(tmp_path)
        assert "not simulation" not in self._cmd(tmp_path, exclude_simulation=False)

    def test_manual_prompt_output_is_tee_captured(self, tmp_path):
        assert "--capture=tee-sys" in self._cmd(tmp_path, tee_output=True)


# ---------------------------------------------------------------------------
# Excel flag handling for target runs
# ---------------------------------------------------------------------------


class TestTargetExcelFlagHandling:
    def _prepare(self, tmp_path):
        (tmp_path / "spec-tests.xml").write_text("<xml/>", encoding="utf-8")
        (tmp_path / "cu-coverage-report.json").write_text("{}", encoding="utf-8")
        return build_default_profile(endpoint="opc.tcp://x:1")

    class _FakeCompleted:
        returncode = 0
        stdout = ""
        stderr = ""

    def test_excel_never_skips_generation(self, tmp_path, monkeypatch):
        profile = self._prepare(tmp_path)
        called = {"ran": False}

        def fake_run(cmd, **kw):
            called["ran"] = True
            return self._FakeCompleted()

        monkeypatch.setattr(tse.subprocess, "run", fake_run)
        result = tse._generate_excel_report(
            profile,
            tmp_path,
            tmp_path / "target-server-cu-report.json",
            run_result="passed",
            base_dir=tmp_path,
            excel_mode="never",
        )
        assert result["status"] == "skipped"
        assert result["reason_code"] == tse.EXCEL_REASON_DISABLED
        assert tse.is_benign_excel_skip(result) is True
        assert called["ran"] is False

    def test_excel_on_success_skips_after_failure(self, tmp_path, monkeypatch):
        profile = self._prepare(tmp_path)
        monkeypatch.setattr(tse.subprocess, "run", lambda cmd, **kw: self._FakeCompleted())
        result = tse._generate_excel_report(
            profile,
            tmp_path,
            tmp_path / "target-server-cu-report.json",
            run_result="failed",
            base_dir=tmp_path,
            excel_mode="on-success",
        )
        assert result["status"] == "skipped"
        assert result["reason_code"] == tse.EXCEL_REASON_ON_SUCCESS_AFTER_FAILURE
        assert tse.is_benign_excel_skip(result) is True

    def test_unknown_skip_reason_code_is_not_benign(self):
        """A skip the runner does not recognise must never be silently accepted."""
        assert tse.is_benign_excel_skip({"status": "skipped", "reason_code": "something_new"}) is False
        assert tse.is_benign_excel_skip({"status": "skipped"}) is False
        assert tse.is_benign_excel_skip({"status": "generated", "reason_code": ""}) is False

    def test_shared_report_xlsx_is_not_mirrored_by_default(self, tmp_path, monkeypatch):
        profile = self._prepare(tmp_path)

        def fake_run(cmd, **kw):
            Path(cmd[cmd.index("--out") + 1]).write_bytes(b"workbook")
            return self._FakeCompleted()

        monkeypatch.setattr(tse.subprocess, "run", fake_run)
        result = tse._generate_excel_report(
            profile,
            tmp_path,
            tmp_path / "target-server-cu-report.json",
            run_result="passed",
            base_dir=tmp_path,
        )
        assert result["status"] == "generated"
        assert result["path"] == str(tmp_path / "report-controller.xlsx")
        assert "copied_to" not in result
        assert not (tmp_path / "test-results" / "report.xlsx").exists()

    def test_excel_out_copies_workbook_to_requested_path(self, tmp_path, monkeypatch):
        profile = self._prepare(tmp_path)

        def fake_run(cmd, **kw):
            Path(cmd[cmd.index("--out") + 1]).write_bytes(b"workbook")
            return self._FakeCompleted()

        monkeypatch.setattr(tse.subprocess, "run", fake_run)
        requested = tmp_path / "elsewhere" / "custom.xlsx"
        result = tse._generate_excel_report(
            profile,
            tmp_path,
            tmp_path / "target-server-cu-report.json",
            run_result="passed",
            base_dir=tmp_path,
            excel_out=requested,
        )
        assert result["status"] == "generated"
        assert result["copied_to"] == str(requested)
        assert requested.exists()

    def test_target_run_never_writes_the_shared_regression_baseline(self, tmp_path, monkeypatch):
        profile = self._prepare(tmp_path)
        captured: dict = {}

        def fake_run(cmd, **kw):
            captured["cmd"] = cmd
            return self._FakeCompleted()

        monkeypatch.setattr(tse.subprocess, "run", fake_run)
        tse._generate_excel_report(
            profile,
            tmp_path,
            tmp_path / "target-server-cu-report.json",
            run_result="passed",
            base_dir=tmp_path,
        )
        assert "--write-baseline" not in captured["cmd"]


# ---------------------------------------------------------------------------
# Result/observation timeout environment wiring
# ---------------------------------------------------------------------------


class TestSpecTestTimeoutEnv:
    def test_active_and_passive_timeouts_are_separate(self, tmp_path):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://target:40451"},
                "triggers": {"result": {"mode": "start_selected_joining", "timeout_seconds": 5}},
                "workflow_execution": {"expected_results": {"timeout_seconds": 60}},
            }
        )
        env = tse._build_spec_test_env(profile, base_dir=tmp_path)
        assert env["OPCUA_TARGET_PASSIVE_OBSERVATION_TIMEOUT_SECONDS"] == "5.0"
        assert env["OPCUA_TARGET_ACTIVE_RESULT_TIMEOUT_SECONDS"] == "60.0"
        assert env["OPCUA_TARGET_RESULT_TIMEOUT_SECONDS"] == "5.0"

    @pytest.mark.parametrize(
        ("classification", "expected"),
        [
            ("single", "1"),
            ("sync", "2"),
            ("batch", "3"),
            ("job", "4"),
            ("stitching", "5"),
            ("intervention", "6"),
            ("text", "7"),
        ],
    )
    def test_required_classification_matches_enum(self, tmp_path, classification, expected):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://target:40451"},
                "workflow_execution": {"expected_results": {"classification": classification}},
            }
        )
        env = tse._build_spec_test_env(profile, base_dir=tmp_path)
        assert env["OPCUA_TARGET_REQUIRED_RESULT_CLASSIFICATION"] == expected


class TestDiscoveryClassificationParsingEdgeCases:
    @pytest.mark.asyncio
    async def test_unreadable_classification_falls_back_to_name_hints(self):
        mock_client = MagicMock()
        mock_client.connect = AsyncMock()
        mock_client.disconnect = AsyncMock()
        mock_client.load_data_type_definitions = AsyncMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)

        mock_jpm = MagicMock()
        mock_gjpl = MagicMock()
        mock_gjpl.nodeid = "node:gjpl"
        bad_process = MagicMock(
            JoiningProcessId="P1",
            JoiningProcessOriginId="O1",
            Name="Batch program",
            Classification="not-an-int",
            AssociatedEntities=[],
        )
        mock_jpm.call_method = AsyncMock(return_value=[[bad_process]])

        with (
            patch("asyncua.Client", return_value=mock_client),
            patch(
                "helpers.node_discovery.find_joining_system",
                new=AsyncMock(return_value=MagicMock()),
            ),
            patch(
                "helpers.node_discovery.read_tool_product_instance_uri",
                new=AsyncMock(return_value="uri:tool1"),
            ),
            patch(
                "helpers.node_discovery.find_child_by_browse_name",
                new=AsyncMock(side_effect=[mock_jpm, mock_gjpl]),
            ),
        ):
            data = await tse.async_discover_target_server("opc.tcp://localhost:40451")

        assert data["processes"][0]["classification"] == 0
        assert data["suggested_selection"]["batch"]["id"] == "P1"


class TestExcelCopyFailureIsNonFatal:
    def test_copy_failure_is_logged_and_run_still_reports_generated(self, tmp_path, monkeypatch):
        (tmp_path / "spec-tests.xml").write_text("<xml/>", encoding="utf-8")
        (tmp_path / "cu-coverage-report.json").write_text("{}", encoding="utf-8")
        profile = build_default_profile(endpoint="opc.tcp://x:1")

        class FakeCompleted:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(cmd, **kw):
            Path(cmd[cmd.index("--out") + 1]).write_bytes(b"workbook")
            return FakeCompleted()

        def boom(*_a, **_kw):
            raise OSError("destination is read-only")

        monkeypatch.setattr(tse.subprocess, "run", fake_run)
        monkeypatch.setattr(tse.shutil, "copy2", boom)
        result = tse._generate_excel_report(
            profile,
            tmp_path,
            tmp_path / "target-server-cu-report.json",
            run_result="passed",
            base_dir=tmp_path,
            excel_out=tmp_path / "elsewhere" / "custom.xlsx",
        )
        assert result["status"] == "generated"
        assert "copied_to" not in result


class TestRunAutomatedExcelReporting:
    def _profile(self):
        return build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://reachable-host:1"},
                "triggers": {"result": {"mode": "simulate_methods"}},
            }
        )

    def _run(self, tmp_path, monkeypatch, excel_meta, capsys, **kwargs):
        monkeypatch.setattr(
            tse,
            "check_endpoint_reachable",
            lambda endpoint, **kw: ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="endpoint_reachable"),
        )
        monkeypatch.setattr(
            tse,
            "run_live_spec_tests",
            lambda *a, **kw: (
                0,
                {
                    "status": "completed",
                    "outcome": "passed",
                    "qualification": {"outcome": "passed"},
                },
            ),
        )
        monkeypatch.setattr(
            tse,
            "_capture_model_inventory",
            lambda profile, output_dir: {
                "status": "completed",
                "path": str(output_dir / "model-inventory.json"),
                "server_node_count": 1,
                "warning_count": 0,
            },
        )
        captured: dict = {}

        def fake_excel(profile, output_dir, report_path, **kw):
            captured.update(kw)
            return excel_meta

        monkeypatch.setattr(tse, "_generate_excel_report", fake_excel)
        rc = tse.run_automated(self._profile(), tmp_path, base_dir=tmp_path, **kwargs)
        return rc, captured, capsys.readouterr().out

    def test_excel_flags_are_forwarded_and_copy_is_logged(self, tmp_path, monkeypatch, capsys):
        rc, captured, out = self._run(
            tmp_path,
            monkeypatch,
            {"status": "generated", "reason": "", "path": "wb.xlsx", "copied_to": "copy.xlsx"},
            capsys,
            excel_mode="always",
            excel_out="copy.xlsx",
        )
        assert rc == 0
        assert captured["excel_mode"] == "always"
        assert captured["excel_out"] == "copy.xlsx"
        assert "Controller Excel report: PASS (wb.xlsx)" in out
        assert "Excel copy:" in out

    def test_intentional_policy_skip_does_not_fail_the_run(self, tmp_path, monkeypatch, capsys):
        rc, _captured, out = self._run(
            tmp_path,
            monkeypatch,
            {
                "status": tse.EXCEL_STATUS_SKIPPED,
                "reason_code": tse.EXCEL_REASON_DISABLED,
                "reason": "disabled (--excel=never)",
                "path": None,
            },
            capsys,
            excel_mode="never",
        )
        assert rc == 0
        assert "Controller Excel report: SKIP (disabled (--excel=never))" in out
        assert "Controller Excel report: PASS" not in out

    def test_on_success_policy_skip_is_benign(self, tmp_path, monkeypatch, capsys):
        """`--excel=on-success` declines the workbook by policy; the excel step
        itself must not add a failure (spec failures fail the run on their own)."""
        rc, _captured, out = self._run(
            tmp_path,
            monkeypatch,
            {
                "status": tse.EXCEL_STATUS_SKIPPED,
                "reason_code": tse.EXCEL_REASON_ON_SUCCESS_AFTER_FAILURE,
                "reason": "tests failed; skipped (--excel=on-success)",
                "path": None,
            },
            capsys,
            excel_mode="on-success",
        )
        assert rc == 0
        assert "Controller Excel report: SKIP (tests failed; skipped (--excel=on-success))" in out
        assert "Controller Excel report: PASS" not in out

    def test_missing_coverage_evidence_fails_the_run(self, tmp_path, monkeypatch, capsys):
        """An otherwise completed spec run with no JUnit/CU artifacts must fail."""
        rc, _captured, out = self._run(
            tmp_path,
            monkeypatch,
            {
                "status": tse.EXCEL_STATUS_FAILED,
                "reason_code": tse.EXCEL_REASON_MISSING_EVIDENCE,
                "reason": "run-scoped coverage evidence is missing after a completed spec run: spec-tests.xml",
                "path": None,
                "missing_artifacts": ["spec-tests.xml"],
            },
            capsys,
        )
        assert rc == 1
        assert "run-scoped coverage evidence is missing" in out
        assert "Coverage evidence for this run is incomplete" in out

    def test_unrecognised_skip_reason_fails_the_run(self, tmp_path, monkeypatch, capsys):
        """Only declared policy skips are benign; anything else fails the run."""
        rc, _captured, out = self._run(
            tmp_path,
            monkeypatch,
            {
                "status": tse.EXCEL_STATUS_SKIPPED,
                "reason_code": "not_a_known_policy",
                "reason": "",
                "path": None,
            },
            capsys,
        )
        assert rc == 1
        assert "no reason reported" in out

    def test_failed_excel_fails_the_run(self, tmp_path, monkeypatch, capsys):
        rc, _captured, out = self._run(
            tmp_path,
            monkeypatch,
            {
                "status": "failed",
                "reason_code": tse.EXCEL_REASON_GENERATOR_ERROR,
                "reason": "generator crashed",
                "path": None,
            },
            capsys,
        )
        assert rc == 1
        assert "Controller Excel report: FAIL (generator crashed)" in out
        assert "Controller Excel report: PASS" not in out


# ---------------------------------------------------------------------------
# Connection security is applied to the discovery and spec-test sessions
# ---------------------------------------------------------------------------


class TestTargetSessionConnectionSecurity:
    @pytest.mark.asyncio
    async def test_discovery_applies_the_declared_security(self):
        from helpers.connection_security import ConnectionSecurity

        mock_client = MagicMock()
        mock_client.connect = AsyncMock()
        mock_client.disconnect = AsyncMock()
        mock_client.load_data_type_definitions = AsyncMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)
        security = ConnectionSecurity(auth_source="environment", username="op", password_env_var="IJT_DISCOVER_PW")
        applied = AsyncMock()

        with (
            patch("asyncua.Client", return_value=mock_client),
            patch("helpers.node_discovery.find_joining_system", new=AsyncMock(return_value=None)),
            patch("helpers.connection_security.apply_connection_security", new=applied),
        ):
            await tse.async_discover_target_server("opc.tcp://localhost:40451", security=security)

        applied.assert_awaited_once()
        await_args = applied.await_args
        assert await_args is not None
        assert await_args.args[1] is security

    @pytest.mark.asyncio
    async def test_discovery_without_a_manifest_stays_anonymous(self):
        mock_client = MagicMock()
        mock_client.connect = AsyncMock()
        mock_client.disconnect = AsyncMock()
        mock_client.load_data_type_definitions = AsyncMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)
        applied = AsyncMock()

        with (
            patch("asyncua.Client", return_value=mock_client),
            patch("helpers.node_discovery.find_joining_system", new=AsyncMock(return_value=None)),
            patch("helpers.connection_security.apply_connection_security", new=applied),
        ):
            await tse.async_discover_target_server("opc.tcp://localhost:40451")

        applied.assert_not_awaited()

    def test_run_discover_target_logs_the_redacted_security_summary(self, monkeypatch, capsys):
        from helpers.connection_security import ConnectionSecurity

        async def fake_discover(endpoint, timeout=15.0, *, security=None, prompt=None):
            return {"endpoint": endpoint, "tools": [], "processes": [], "suggested_yaml": ""}

        monkeypatch.setattr(tse, "async_discover_target_server", fake_discover)
        security = ConnectionSecurity(auth_source="environment", username="op", password_env_var="IJT_PW")
        assert tse.run_discover_target("opc.tcp://localhost:40451", security=security) == 0

    def test_spec_test_env_withholds_prompting_by_default(self, tmp_path):
        from helpers.target_server_cu_config import build_execution_profile

        profile = build_execution_profile({"schema_version": 1, "target": {"endpoint": "opc.tcp://localhost:40451"}})
        env = tse._build_spec_test_env(profile, base_dir=tmp_path)
        assert "OPCUA_TARGET_INTERACTIVE_PROMPTS" not in env

    def test_spec_test_env_enables_prompting_for_an_interactive_run(self, tmp_path, monkeypatch):
        from helpers.target_server_cu_config import build_execution_profile

        monkeypatch.setenv("OPCUA_TARGET_INTERACTIVE_PROMPTS", "1")
        profile = build_execution_profile({"schema_version": 1, "target": {"endpoint": "opc.tcp://localhost:40451"}})
        assert (
            tse._build_spec_test_env(profile, base_dir=tmp_path, interactive_prompts=True)[
                "OPCUA_TARGET_INTERACTIVE_PROMPTS"
            ]
            == "1"
        )

    def test_spec_test_env_clears_inherited_prompt_permission(self, tmp_path, monkeypatch):
        from helpers.target_server_cu_config import build_execution_profile

        monkeypatch.setenv("OPCUA_TARGET_INTERACTIVE_PROMPTS", "1")
        profile = build_execution_profile({"schema_version": 1, "target": {"endpoint": "opc.tcp://localhost:40451"}})
        env = tse._build_spec_test_env(profile, base_dir=tmp_path, interactive_prompts=False)
        assert "OPCUA_TARGET_INTERACTIVE_PROMPTS" not in env

    def test_capture_model_inventory_success(self, tmp_path, monkeypatch):
        from helpers.sut_manifest import render_manifest_yaml

        manifest_file = tmp_path / "test.sut.yaml"
        manifest_file.write_text(render_manifest_yaml("simulator"))
        profile = build_execution_profile(
            {"schema_version": 1, "target": {"endpoint": "opc.tcp://localhost:40451"}},
            source_path=str(manifest_file),
        )
        fake_inv = {"complete": True, "server_inventory": {"node_count": 42, "warnings": []}}
        monkeypatch.setattr("helpers.model_inventory.write_model_inventory", lambda *args, **kwargs: fake_inv)
        res = tse._capture_model_inventory(profile, tmp_path)
        assert res["status"] == "completed"
        assert res["server_node_count"] == 42
        assert res["warning_count"] == 0

    def test_run_automated_inventory_failure(self, tmp_path, monkeypatch):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://localhost:40451"},
                "triggers": {"result": {"mode": "simulate_methods"}},
            }
        )
        monkeypatch.setattr(
            tse,
            "check_endpoint_reachable",
            lambda endpoint, **kw: ReadinessOutcome(outcome=OUTCOME_PASSED, check_name="endpoint_reachable"),
        )
        monkeypatch.setattr(tse, "_capture_model_inventory", MagicMock(side_effect=RuntimeError("inventory boom")))
        monkeypatch.setattr(tse, "run_live_spec_tests", lambda *args, **kwargs: (0, {"status": "completed"}))
        monkeypatch.setattr(tse, "_generate_excel_report", lambda *args, **kwargs: {"status": "skipped"})
        rc = tse.run_automated(profile, tmp_path)
        assert rc == 1

    @pytest.mark.asyncio
    async def test_async_discover_reads_nested_joining_process_metadata(self):
        from types import SimpleNamespace

        mock_client = MagicMock()
        mock_client.connect = AsyncMock()
        mock_client.disconnect = AsyncMock()
        mock_client.load_data_type_definitions = AsyncMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)

        job_entry = SimpleNamespace(
            JoiningProcessId="job-1",
            JoiningProcessOriginId="orig-1",
            JoiningProcessMetaData=SimpleNamespace(
                Name="MultiStepJob",
                Classification=5,
                AssociatedEntities=[SimpleNamespace(Name="SelectionName", EntityId="JobSel")],
            ),
        )
        jpm = MagicMock()
        jpm.call_method = AsyncMock(return_value=[[job_entry]])
        gjpl = SimpleNamespace(nodeid="ns=2;i=99")

        with (
            patch("asyncua.Client", return_value=mock_client),
            patch(
                "helpers.node_discovery.find_joining_system",
                new=AsyncMock(return_value=MagicMock()),
            ),
            patch(
                "helpers.node_discovery.read_tool_product_instance_uri",
                new=AsyncMock(return_value="urn:tool:1"),
            ),
            patch(
                "helpers.node_discovery.find_child_by_browse_name",
                new=AsyncMock(side_effect=[jpm, gjpl]),
            ),
        ):
            data = await tse.async_discover_target_server("opc.tcp://localhost:40451")

        assert len(data["processes"]) == 1
        proc = data["processes"][0]
        assert proc["id"] == "job-1"
        assert proc["name"] == "MultiStepJob"
        assert proc["classification"] == 5
        assert proc["selection_name"] == "JobSel"
