from __future__ import annotations

import re
from pathlib import Path

import yaml

from scripts.tool_bootstrap import UV_VERSION

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKER_BUILD_PUSH_ACTION = "docker/build-push-action"
_WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

# These workflow contracts should assert stable policy, not Renovate-managed
# action revisions. If a workflow action is intentionally digest/SHA-pinned,
# match the action name plus the 40-character commit SHA shape.
_SHA_PINNED_ACTION_RE = re.compile(r"(?P<action>[^@\s]+/[^@\s]+)@[0-9a-f]{40}")
_SHA_PINNED_ACTION_LINE_RE = re.compile(
    r"uses:\s*(?P<action>[^@\s]+/[^@\s]+)@[0-9a-f]{40}\s+#\s*(?P<version>v\S+)"
)
_FULL_SEMVER_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")


def _is_sha_pinned_action(uses: str | None, action: str) -> bool:
    if not uses:
        return False
    match = _SHA_PINNED_ACTION_RE.fullmatch(uses)
    return bool(match and match.group("action") == action)


def _workflow(name: str):
    path = REPO_ROOT / ".github" / "workflows" / name
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_bash_workflow_command_file_redirects_are_quoted() -> None:
    offenders: list[str] = []
    for workflow_path in sorted(_WORKFLOWS_DIR.glob("*.yml")):
        for line_number, line in enumerate(
            workflow_path.read_text(encoding="utf-8").splitlines(), 1
        ):
            if re.search(r">>\s*\$(?:GITHUB_PATH|GITHUB_ENV|GITHUB_OUTPUT)\b", line):
                offenders.append(f"{workflow_path.name}:{line_number}")
    assert not offenders, (
        "Quote Bash command-file redirect paths to prevent word splitting: " + ", ".join(offenders)
    )


def test_runner_jobs_provision_pinned_uv_before_execution() -> None:
    pin = (REPO_ROOT / ".uv-version").read_text(encoding="utf-8").strip()
    assert pin == UV_VERSION
    for workflow_name, job_name, run_step in (
        ("integration.yml", "live-webclient", "Run Web Client local live suite"),
        ("integration.yml", "console-client-opcua-security", "Run Console OPC UA security tests"),
        (
            "internal-private-envelope.yml",
            "private-envelope-validation",
            "Run root Web Client static suite with private modules required",
        ),
        (
            "web-client-compatibility-smoke.yml",
            "web-client-compatibility-smoke",
            "Run Web Client — Browser Compatibility Smoke",
        ),
    ):
        workflow = _workflow(workflow_name)
        steps = workflow["jobs"][job_name]["steps"]
        setup_index = next(
            index
            for index, step in enumerate(steps)
            if step.get("uses") == "$/.github/actions/setup-uv-pypi"
        )
        run_index = next(index for index, step in enumerate(steps) if step.get("name") == run_step)
        assert setup_index < run_index


def test_workflows_never_use_astral_setup_uv() -> None:
    """Fail hard if astral-sh/setup-uv returns (PyPI channel race)."""
    offenders: list[str] = []
    for workflow_path in sorted(_WORKFLOWS_DIR.glob("*.yml")):
        for line_number, line in enumerate(
            workflow_path.read_text(encoding="utf-8").splitlines(), 1
        ):
            if "astral-sh/setup-uv" in line:
                offenders.append(f"{workflow_path.name}:{line_number}")
            if "./.github/actions/setup-uv-pypi" in line:
                offenders.append(f"{workflow_path.name}:{line_number}:use $/ not ./")
    assert not offenders, (
        "Use $/.github/actions/setup-uv-pypi (PyPI pin from .uv-version), not "
        "astral-sh/setup-uv or ./ local refs: " + ", ".join(offenders)
    )


def test_sha_pinned_workflow_actions_use_exact_version_comments() -> None:
    offenders: list[str] = []
    for workflow_path in sorted(_WORKFLOWS_DIR.glob("*.yml")):
        for line_number, line in enumerate(
            workflow_path.read_text(encoding="utf-8").splitlines(), 1
        ):
            if "uses:" not in line or not re.search(r"@[0-9a-f]{40}\b", line):
                continue
            match = _SHA_PINNED_ACTION_LINE_RE.search(line)
            if not match:
                offenders.append(
                    f"{workflow_path.relative_to(REPO_ROOT)}:{line_number}: missing version comment"
                )
                continue
            version = match.group("version")
            if not _FULL_SEMVER_TAG_RE.fullmatch(version):
                offenders.append(
                    f"{workflow_path.relative_to(REPO_ROOT)}:{line_number}: "
                    f"use exact semver tag, not {version}"
                )

    assert not offenders, (
        "SHA-pinned workflow actions must include exact version comments "
        "(for example `# v7.0.1`, not `# v7`) so zizmor ref-version-mismatch "
        "does not reopen after dependency updates:\n" + "\n".join(offenders)
    )


def _summary_step(workflow_name: str):
    workflow = _workflow(workflow_name)
    steps = workflow["jobs"]["report"]["steps"]
    return next(step for step in steps if step.get("name") == "Generate Summary Table")


def _report_step(workflow_name: str, step_name: str):
    workflow = _workflow(workflow_name)
    steps = workflow["jobs"]["report"]["steps"]
    return next(step for step in steps if step.get("name") == step_name)


def test_ci_summary_step_invokes_extracted_module() -> None:
    step = _summary_step("ci.yml")
    workflow = _workflow("ci.yml")

    assert workflow["jobs"]["report"]["permissions"]["actions"] == "read"
    assert step["run"].strip() == "python3 reporting/ci_run_summary.py"
    assert "PYEOF" not in step["run"]
    assert set(step["env"]) == {
        "WEB_PY_RESULT",
        "WEB_JS_RESULT",
        "CONSOLE_RESULT",
        "PERF_CLIENT_RESULT",
        "NODE_RESULT",
        "DOCKER_RESULT",
        "CS_UNIT_RESULT",
        "CS_VULN_RESULT",
        "TC_RESULT",
        "SS_WIN_RESULT",
        "AL_RESULT",
        "ZZ_RESULT",
        "PC_RESULT",
        "WEB_PY_RUFF",
        "WEB_PY_MYPY",
        "WEB_JS_ESLINT",
        "CONSOLE_RUFF",
        "CONSOLE_MYPY",
        "PERF_CLIENT_RUFF",
        "PERF_CLIENT_MYPY",
        "NODE_ESLINT",
        "CS_BUILD",
        "CS_FORMAT",
        "CS_VULN",
        "TC_RUFF",
        "TC_MYPY",
        "GH_SHA",
        "GH_BRANCH",
        "GH_RUN_NUMBER",
        "GH_RUN_URL",
        "GH_REPOSITORY",
        "GH_RUN_ID",
        "GH_API_URL",
        "GH_TOKEN",
        "REPORT_JOB_NAME",
        "SUMMARY_MARKDOWN_OUT",
    }


def test_ci_timing_artifacts_are_collected_from_report_job() -> None:
    collect_step = _report_step("ci.yml", "Collect Timing JSON")
    upload_step = _report_step("ci.yml", "Upload Timing Artifacts")

    assert collect_step["run"].strip() == "python3 scripts/reporting/collect_timing.py"
    assert collect_step["env"]["TIMING_WORKFLOW_NAME"] == "CI — Unit, Static, and Smoke Gates"
    assert collect_step["env"]["TIMING_OUTPUT_DIR"] == "timing-results"
    assert collect_step["env"]["REPORT_JOB_NAME"] == "📋 CI Report"
    assert upload_step["with"]["name"] == "timing-ci"
    assert upload_step["with"]["path"] == "timing-results/"


def test_ci_workflow_has_no_dorny_steps_and_no_checks_write() -> None:
    workflow = _workflow("ci.yml")
    uses_dorny = [
        step.get("uses", "")
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "dorny" in str(step.get("uses", ""))
    ]
    assert not uses_dorny, f"ci.yml must not use dorny action: {uses_dorny}"

    top_permissions = workflow.get("permissions", {})
    if isinstance(top_permissions, dict):
        assert top_permissions.get("checks") != "write"

    checks_write_jobs = [
        job_id
        for job_id, job in workflow["jobs"].items()
        if isinstance(job.get("permissions"), dict) and job["permissions"].get("checks") == "write"
    ]
    assert not checks_write_jobs, f"ci.yml jobs must not have checks: write: {checks_write_jobs}"


def test_ci_outcome_pie_chart_removed_q11() -> None:
    report_script = (REPO_ROOT / "reporting" / "ci_run_summary.py").read_text(encoding="utf-8")

    assert '"pie1"' not in report_script
    assert '"pie2"' not in report_script
    assert '"pie3"' not in report_script
    assert "pie showData" not in report_script
    assert '["✅", "Passed"' in report_script
    assert '["⏭️", "Skipped"' in report_script


def test_ci_expected_summary_has_no_dash_only_cells() -> None:
    expected_summary = (
        REPO_ROOT / "tests" / "reporting" / "fixtures" / "expected" / "ci_summary.md"
    ).read_text(encoding="utf-8")

    assert not re.search(r"\|\s*—\s*(?=\|)", expected_summary)


def test_ci_docker_smoke_suppresses_docker_build_summary_noise() -> None:
    workflow = _workflow("ci.yml")
    docker_smoke = workflow["jobs"]["docker-smoke"]
    build_steps = [
        step
        for step in docker_smoke["steps"]
        if _is_sha_pinned_action(step.get("uses"), DOCKER_BUILD_PUSH_ACTION)
    ]

    assert build_steps and len(build_steps) == 1
    assert docker_smoke["env"]["DOCKER_BUILD_SUMMARY"] == "false"
    assert docker_smoke["env"]["DOCKER_BUILD_RECORD_UPLOAD"] == "false"


def test_ci_all_checks_comment_matches_current_ruleset_truth() -> None:
    workflow_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    old_comment = 'Rule: configure branch protection to require only "All checks passed".'

    assert (
        "The main ruleset requires this aggregate alongside the CodeQL Analyze checks."
        in workflow_text
    )
    assert "currently requires only the CodeQL Analyze contexts" not in workflow_text
    assert old_comment not in workflow_text


def test_ci_csharp_unit_excludes_dedicated_live_and_security_suites() -> None:
    workflow = _workflow("ci.yml")
    csharp_unit = workflow["jobs"]["csharp-unit"]
    test_step = next(
        step for step in csharp_unit["steps"] if step.get("name") == "Run xUnit Unit Tests"
    )

    assert '--filter "Category!=Live&Category!=OpcUaSecurity"' in test_step["run"]


def test_integration_summary_step_invokes_extracted_module() -> None:
    workflow = _workflow("integration.yml")
    step = _summary_step("integration.yml")

    assert workflow["name"] == "System Tests — Live OPC UA, Browser, Docker, Specification Testing"
    assert workflow["jobs"]["report"]["name"] == "📋 System Tests Report"
    assert "resolve-browser-image" in workflow["jobs"]["report"]["needs"]
    assert step["run"].strip() == "python3 reporting/system_tests_run_summary.py"
    assert "PYEOF" not in step["run"]
    assert step["env"]["REPORT_JOB_NAME"] == "📋 System Tests Report"
    assert set(step["env"]) == {
        "SD_RESULT",
        "WD_RESULT",
        "TC_RESULT",
        "WC_RESULT",
        "WB_RESULT",
        "CON_RESULT",
        "CS_RESULT",
        "CS_OPCUA_SECURITY_RESULT",
        "CONSOLE_OPCUA_SECURITY_RESULT",
        "BROWSER_IMAGE_PLAN",
        "BROWSER_IMAGE_REF",
        "BROWSER_IMAGE_INPUTS_FINGERPRINT",
        "GH_SHA",
        "GH_BRANCH",
        "GH_RUN_NUMBER",
        "GH_RUN_URL",
        "GH_REPOSITORY",
        "GH_RUN_ID",
        "GH_API_URL",
        "GH_TOKEN",
        "REPORT_JOB_NAME",
        "SUMMARY_MARKDOWN_OUT",
    }


def test_integration_test_client_uses_existing_simulator_capabilities() -> None:
    workflow = _workflow("integration.yml")
    steps = workflow["jobs"]["int-testclient"]["steps"]
    relevant_steps = [
        step
        for step in steps
        if step.get("name")
        in {
            "Run IJT Test Client tests (all tests)",
            "Generate Excel report and CI Step Summary",
        }
    ]

    assert len(relevant_steps) == 2
    for step in relevant_steps:
        working_directory = REPO_ROOT / step["working-directory"]
        capabilities = working_directory / step["env"]["OPCUA_CAPABILITIES_FILE"]
        assert capabilities.is_file(), (
            f"{step['name']} references missing capabilities file: "
            f"{capabilities.relative_to(REPO_ROOT)}"
        )


def test_browser_image_resolver_does_not_write_step_summary_directly() -> None:
    workflow = _workflow("integration.yml")
    resolve_steps = workflow["jobs"]["resolve-browser-image"]["steps"]
    resolver_body = "\n".join(str(step.get("run") or "") for step in resolve_steps)

    assert "GITHUB_STEP_SUMMARY" not in resolver_body
    assert "IJT Browser CI image resolved" not in resolver_body


def test_integration_timing_artifacts_are_collected_from_report_job() -> None:
    collect_step = _report_step("integration.yml", "Collect Timing JSON")
    upload_step = _report_step("integration.yml", "Upload Timing Artifacts")

    assert collect_step["run"].strip() == "python3 scripts/reporting/collect_timing.py"
    assert (
        collect_step["env"]["TIMING_WORKFLOW_NAME"]
        == "System Tests — Live OPC UA, Browser, Docker, Specification Testing"
    )
    assert collect_step["env"]["TIMING_OUTPUT_DIR"] == "timing-results"
    assert collect_step["env"]["REPORT_JOB_NAME"] == "📋 System Tests Report"
    assert upload_step["with"]["name"] == "timing-system-tests"
    assert upload_step["with"]["path"] == "timing-results/"


def test_integration_workflow_has_no_dorny_steps_and_no_checks_write() -> None:
    workflow = _workflow("integration.yml")
    uses_dorny = [
        step.get("uses", "")
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "dorny" in str(step.get("uses", ""))
    ]
    assert not uses_dorny, f"integration.yml must not use dorny action: {uses_dorny}"

    top_permissions = workflow.get("permissions", {})
    if isinstance(top_permissions, dict):
        assert top_permissions.get("checks") != "write"

    checks_write_jobs = [
        job_id
        for job_id, job in workflow["jobs"].items()
        if isinstance(job.get("permissions"), dict) and job["permissions"].get("checks") == "write"
    ]
    assert not checks_write_jobs, (
        f"integration.yml jobs must not have checks: write: {checks_write_jobs}"
    )


def test_integration_docker_jobs_suppress_build_summary_noise() -> None:
    workflow = _workflow("integration.yml")
    for job_name in ("server-smoke-docker", "webclient-docker"):
        job = workflow["jobs"][job_name]
        build_steps = [
            step
            for step in job["steps"]
            if _is_sha_pinned_action(step.get("uses"), DOCKER_BUILD_PUSH_ACTION)
        ]

        assert build_steps and len(build_steps) == 2
        assert job["env"]["DOCKER_BUILD_SUMMARY"] == "false"
        assert job["env"]["DOCKER_BUILD_RECORD_UPLOAD"] == "false"
        assert "DOCKERHUB_USERNAME" in job["env"]


def test_integration_performance_hotspots_uses_table_not_mermaid() -> None:
    report_script = (REPO_ROOT / "reporting" / "system_tests_run_summary.py").read_text(
        encoding="utf-8"
    )

    assert "```mermaid" not in report_script
    assert "gantt" not in report_script
    assert "| Source | Item | Duration | Status |" in report_script
    assert "Bottleneck Spotlight" in report_script


def test_integration_paths_include_reporting_modules() -> None:
    workflow = _workflow("integration.yml")
    triggers = workflow.get("on", workflow.get(True, {}))

    assert "reporting/**" in triggers["push"]["paths"]
    assert "reporting/**" in triggers["pull_request"]["paths"]
    assert "scripts/reporting/**" in triggers["push"]["paths"]
    assert "scripts/reporting/**" in triggers["pull_request"]["paths"]


def _first_number(path: Path, pattern: str) -> float:
    match = re.search(pattern, path.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, f"{pattern!r} not found in {path.relative_to(REPO_ROOT)}"
    return float(match.group(1))


def test_ci_summary_coverage_gates_match_real_gates() -> None:
    """The CI summary must show the thresholds that actually gate each job."""
    from reporting.ci_run_summary import COVERAGE_GATES

    r2 = REPO_ROOT / "OPC_UA_Clients" / "Release2"
    r1 = REPO_ROOT / "OPC_UA_Clients" / "Release1"
    fail_under = r"^fail_under\s*=\s*(\d+(?:\.\d+)?)"
    vitest_lines = r"thresholds:\s*\{\s*lines:\s*(\d+(?:\.\d+)?)"
    real = {
        "web-client-python": _first_number(r2 / "IJT_Web_Client" / "pyproject.toml", fail_under),
        "web-client-js": _first_number(r2 / "IJT_Web_Client" / "vitest.config.mjs", vitest_lines),
        "console-client": _first_number(r2 / "IJT_Console_Client" / "pyproject.toml", fail_under),
        "performance-client": _first_number(
            r2 / "IJT_Performance_Client" / "run_all_tests.py", r"--cov-fail-under=(\d+(?:\.\d+)?)"
        ),
        "node-client": _first_number(r1 / "IJT_Node_Client" / "vitest.config.mjs", vitest_lines),
        "csharp-unit": _first_number(
            r2 / "IJT_CSharp_Client" / "run_all_tests.py",
            r"^_COVERAGE_THRESHOLD\s*=\s*(\d+(?:\.\d+)?)",
        ),
        "test-client": _first_number(r2 / "IJT_Test_Client" / "pyproject.toml", fail_under),
    }
    assert real == COVERAGE_GATES


def test_ci_workflow_does_not_override_coverage_gates() -> None:
    """Only the Performance Client (no coverage config in pyproject) may pass --cov-fail-under;
    every other Python job must use its pyproject.toml fail_under so local and CI agree."""
    from reporting.ci_run_summary import COVERAGE_GATES

    workflow = _workflow("ci.yml")
    for job_id, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            for value in re.findall(r"--cov-fail-under=(\d+(?:\.\d+)?)", str(step.get("run", ""))):
                assert job_id == "performance-client", (
                    f"{job_id} overrides the pyproject coverage gate"
                )
                assert float(value) == COVERAGE_GATES["performance-client"]


def test_public_portal_workflow_contracts_and_private_envelope_exclusion() -> None:
    portal_wf = _workflow("publish-public-reports.yml")
    triggers = portal_wf.get("on", portal_wf.get(True, {}))
    assert "workflow_call" in triggers
    assert "workflow_dispatch" in triggers
    assert "workflow_run" not in triggers
    assert portal_wf.get("permissions") == {"contents": "read"}
    assert portal_wf.get("env", {}).get("FORCE_JAVASCRIPT_ACTIONS_TO_NODE24") is True

    portal_job = portal_wf["jobs"]["publish-portal"]
    assert portal_job["timeout-minutes"] == 10
    assert portal_job["concurrency"]["group"] == "public-observability-portal-publish"
    assert portal_job["concurrency"]["cancel-in-progress"] is False
    assert portal_job["permissions"] == {"actions": "read", "contents": "write"}

    steps = portal_job["steps"]
    step_names = [s.get("name", "") for s in steps]
    fetch_idx = step_names.index("Fetch existing public-reports-state branch (if present)")
    download_idx = step_names.index("Download workflow artifacts for target run")
    build_idx = step_names.index("Build static portal and harvest sanitized job logs")
    push_idx = step_names.index("Force-push single-commit orphan snapshot to public-reports-state")
    assert fetch_idx < download_idx < build_idx < push_idx

    build_step = steps[build_idx]
    assert "python3 scripts/reporting/build_public_portal.py" in build_step["run"]
    assert "GH_TOKEN" in build_step["env"]

    push_step = steps[push_idx]
    assert "git init --quiet -b public-reports-state" in push_step["run"]
    assert "push --force origin HEAD:refs/heads/public-reports-state" in push_step["run"]

    # Token must travel via an http extraheader, never embedded in a remote URL.
    fetch_run = steps[fetch_idx]["run"]
    for script in (fetch_run, push_step["run"]):
        assert "x-access-token:${GH_TOKEN}@" not in script
        assert "http.https://github.com/.extraheader=" in script

    # git ls-remote: rc 0 = exists, rc 2 = missing; any other rc (network/auth) must abort
    # instead of silently initializing an empty site and force-pushing over history.
    assert "ls-remote --exit-code --heads" in fetch_run
    assert '[ "$rc" -eq 0 ]' in fetch_run
    assert '[ "$rc" -eq 2 ]' in fetch_run
    assert 'exit "$rc"' in fetch_run

    dispatch_inputs = triggers["workflow_dispatch"]["inputs"]
    assert dispatch_inputs["target_run_number"]["default"] == ""


def test_public_portal_step_ordering_and_caller_allowlist_across_all_workflows() -> None:
    """Only ci.yml and integration.yml may call publish-public-reports.yml, and
    both must export summary.md after Generate Summary Table and before Upload Timing Artifacts."""
    callers: set[str] = set()
    for workflow_path in sorted(_WORKFLOWS_DIR.glob("*.yml")):
        wf = _workflow(workflow_path.name)
        for job in wf.get("jobs", {}).values():
            if job.get("uses") == "$/.github/workflows/publish-public-reports.yml":
                callers.add(workflow_path.name)
            for step in job.get("steps", []):
                assert "publish-public-reports.yml" not in str(step.get("uses", ""))

    assert callers == {"ci.yml", "integration.yml"}, (
        f"Strictly only ci.yml and integration.yml may publish to public portal, got: {callers}"
    )

    for wf_name, expected_slug in (("ci.yml", "ci"), ("integration.yml", "integration")):
        wf = _workflow(wf_name)
        report_steps = wf["jobs"]["report"]["steps"]
        summary_idx = next(
            i for i, s in enumerate(report_steps) if s.get("name") == "Generate Summary Table"
        )
        export_idx = next(
            i
            for i, s in enumerate(report_steps)
            if s.get("name") == "Export Summary Markdown and Append Public Portal Links"
        )
        upload_idx = next(
            i for i, s in enumerate(report_steps) if s.get("name") == "Upload Timing Artifacts"
        )
        assert summary_idx < export_idx < upload_idx, (
            f"{wf_name}: Export Summary Markdown must run after Generate Summary Table "
            f"and before Upload Timing Artifacts ({summary_idx}, {export_idx}, {upload_idx})"
        )

        export_step = report_steps[export_idx]
        assert "timing-results/summary.md" in export_step["run"]
        assert '>> "$GITHUB_STEP_SUMMARY"' in export_step["run"]
        assert 'cp "$GITHUB_STEP_SUMMARY"' not in export_step["run"]
        generate_step = report_steps[summary_idx]
        assert generate_step["env"]["SUMMARY_MARKDOWN_OUT"] == "timing-results/summary.md"

        pub_job = wf["jobs"]["publish-public-report"]
        assert pub_job["needs"] == ["report"]
        assert pub_job["uses"] == "$/.github/workflows/publish-public-reports.yml"
        assert "github.ref == 'refs/heads/main'" in pub_job["if"]
        assert "github.event_name != 'pull_request'" in pub_job["if"]
        assert pub_job["with"]["workflow_slug"] == expected_slug


def test_readme_public_portal_links_match_generated_paths() -> None:
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    base_url = "https://umati.github.io/UA-for-Industrial-Joining-Technologies"
    for expected_url in (
        f"{base_url}/",
        f"{base_url}/latest/ci/",
        f"{base_url}/latest/integration/",
    ):
        assert expected_url in readme_text, f"README.md missing public portal URL: {expected_url}"
    assert "report.html" not in readme_text
    assert "report.xlsx" not in readme_text
