"""Offline process and artifact isolation checks. Never contact a controller."""

from __future__ import annotations

import importlib
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))
runner = importlib.import_module("run_all_tests")
ownership = importlib.import_module("runner_ownership")


def _lock_child(path: Path, *, shared: bool) -> subprocess.Popen:
    source = (
        "import sys; from pathlib import Path; "
        f"sys.path.insert(0, {str(Path(ownership.__file__).parent)!r}); "
        "from runner_ownership import resource_lock; "
        f"lease = resource_lock(Path(sys.argv[1]), shared={shared!r}); "
        "lease.__enter__(); print('ready', flush=True); sys.stdin.readline(); lease.__exit__(None,None,None)"
    )
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", source, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "ready"
    return process


def _stop_child(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.kill()
    process.communicate(timeout=10)


@pytest.mark.parametrize("shared", [False, True])
def test_held_os_lock_blocks_writer_and_crash_releases_it(tmp_path, shared):
    path = tmp_path / "resource.lock"
    child = _lock_child(path, shared=shared)
    try:
        with pytest.raises(ownership.ResourceInUse):
            with ownership.resource_lock(path):
                pytest.fail("A live process owns the resource")
        if shared:
            with ownership.resource_lock(path, shared=True):
                pass
    finally:
        _stop_child(child)
    with ownership.resource_lock(path):
        pass
    assert path.is_file()


def test_target_aliases_resolve_to_identical_locks(monkeypatch, tmp_path):
    def resolve(host, port, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.17", port))]

    monkeypatch.setattr(ownership.socket, "getaddrinfo", resolve)
    first = ownership.target_identity("opc.tcp://CONTROLLER.EXAMPLE.:40451/path")[2]
    second = ownership.target_identity("opc.tcp://127.0.0.17:40451/other")[2]
    assert first == second
    with ownership.claim_targets(tmp_path, first):
        with pytest.raises(ownership.ResourceInUse):
            with ownership.claim_targets(tmp_path, second):
                pytest.fail("Aliases must not create independent campaigns")
        with ownership.claim_targets(tmp_path, ("independent-controller",)):
            pass


def test_child_shared_target_lease_prevents_reclaim_after_launcher_exit(tmp_path):
    child = None
    try:
        with ownership.claim_targets(tmp_path, ("controller",)) as paths:
            child = _lock_child(paths[0], shared=True)
        with pytest.raises(ownership.ResourceInUse):
            with ownership.claim_targets(tmp_path, ("controller",)):
                pytest.fail("A surviving child still owns this target")
    finally:
        if child is not None:
            _stop_child(child)
    with ownership.claim_targets(tmp_path, ("controller",)):
        pass


def test_resolution_failure_is_explicit(monkeypatch):
    def fail(*_args, **_kwargs):
        raise socket.gaierror("offline")

    monkeypatch.setattr(ownership.socket, "getaddrinfo", fail)
    with pytest.raises(ValueError, match="Cannot resolve"):
        ownership.target_identity("opc.tcp://controller.example:40451")


def test_unique_outputs_do_not_overwrite_identical_profile_runs(tmp_path):
    first = runner._make_unique_run_dir(tmp_path, "same-profile")
    second = runner._make_unique_run_dir(tmp_path, "same-profile")
    assert first != second
    assert first.is_dir() and second.is_dir()


@pytest.mark.parametrize("code,preserve", [(0, False), (1, False), (6, False), (0, True)])
@pytest.mark.parametrize("custom_output", [False, True])
def test_isolated_lane_retains_reports_and_only_cleans_successful_owned_temp(
    tmp_path, monkeypatch, code, preserve, custom_output
):
    from helpers import runner_plan

    here = tmp_path / "client"
    here.mkdir()
    results = here / "test-results" / "runs"
    sibling = here / "tmp" / "runs" / "earlier-failed-run"
    sibling.mkdir(parents=True)
    (sibling / "evidence.txt").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(runner, "_HERE", here)
    monkeypatch.setattr(runner, "_OWNERSHIP_DIR", tmp_path / "locks")
    runner._OWNERSHIP_DIR.mkdir()
    runner._prepared_environment_path().write_text('{"fingerprint": "test"}', encoding="utf-8")
    monkeypatch.setattr(runner, "_verify_prepared_environment", lambda: None)
    monkeypatch.setattr(runner, "_relaunch_if_needed", lambda: None)
    for name in (
        "_TMP_DIR",
        "_RESULTS_DIR",
        "_DEFAULT_JUNIT",
        "_DEFAULT_EXCEL_OUT",
        "_ISOLATED_RESULTS",
        "_ISOLATED_PLAN",
    ):
        monkeypatch.setattr(runner, name, getattr(runner, name))
    for key in (
        "IJT_ISOLATED_RUN_TMP",
        "IJT_RUN_LEASES",
        "IJT_RUN_TARGET_TOKENS",
        "IJT_RUN_ENVIRONMENT",
        "SKIP_VENV_INSTALL",
        "COVERAGE_FILE",
        "MYPY_CACHE_DIR",
        "RUFF_CACHE_DIR",
        "TMP",
        "TEMP",
        "TMPDIR",
    ):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("IJT_RUNNER_NO_DELETE", "1" if preserve else "0")
    original_plan = runner_plan.resolve_run_plan

    def plan(args):
        from dataclasses import replace

        return replace(original_plan(args, env={}), output_dir=results if custom_output else None)

    monkeypatch.setattr(runner_plan, "resolve_run_plan", plan)
    pruned: list[Path] = []
    original_prune = runner._prune_lane_reports

    def prune(active):
        assert os.environ["IJT_RUNNER_NO_DELETE"] == ("1" if preserve else "0")
        pruned.append(active)
        original_prune(active)

    monkeypatch.setattr(runner, "_prune_lane_reports", prune)
    observed: dict[str, Path] = {}

    def run():
        work = Path(os.environ["IJT_ISOLATED_RUN_TMP"])
        observed["work"] = work
        observed["reports"] = runner._RESULTS_DIR
        assert Path(os.environ["COVERAGE_FILE"]).parent == work
        assert json.loads(os.environ["IJT_RUN_LEASES"])[-1] == str(work / "run.lock")
        (runner._RESULTS_DIR / "report.json").write_text("{}", encoding="utf-8")
        with pytest.raises(ownership.ResourceInUse):
            with ownership.resource_lock(work / "run.lock"):
                pytest.fail("Workspace lease must cover the whole run")
        report_lock = runner._RESULTS_DIR.parent / ".run-locks" / f"{runner._RESULTS_DIR.name}.lock"
        assert str(report_lock) in json.loads(os.environ["IJT_RUN_LEASES"])
        with pytest.raises(ownership.ResourceInUse):
            with ownership.resource_lock(report_lock):
                pytest.fail("Report ownership must survive in descendant test processes")
        return code

    monkeypatch.setattr(runner, "main", run)
    argv = ["--phase1", "--isolated-run", "--no-auto-install-tools"]
    if custom_output:
        argv.extend(["--output-dir", str(results)])
    args = runner._build_parser().parse_args(argv)
    assert runner._run_isolated(args) == code
    assert observed["work"].exists() == (code != 0 or preserve)
    assert (observed["reports"] / "report.json").is_file()
    assert json.loads((observed["reports"] / "run-state.json").read_text(encoding="utf-8"))["exit_code"] == code
    assert pruned == ([] if custom_output else [observed["reports"]])
    assert (sibling / "evidence.txt").read_text(encoding="utf-8") == "keep"


def test_isolated_session_cleanup_never_walks_sibling_workspaces(monkeypatch, tmp_path):
    import conftest

    monkeypatch.setenv("IJT_ISOLATED_RUN_TMP", str(tmp_path))

    def forbidden(*_args, **_kwargs):
        pytest.fail("Isolated pytest must not run a checkout-wide cleanup")

    monkeypatch.setattr(conftest.os, "walk", forbidden)
    conftest._sessionfinish_cleanup(object())


def test_prepared_environment_drift_fails_before_running(tmp_path, monkeypatch):
    project = tmp_path / "client"
    project.mkdir()
    python = project / "python"
    python.write_bytes(b"interpreter")
    for name in ("pyproject.toml", "uv.lock"):
        (project / name).write_text("original", encoding="utf-8")
    monkeypatch.setattr(runner, "_HERE", project)
    monkeypatch.setattr(runner, "_OWNERSHIP_DIR", tmp_path)
    monkeypatch.setattr(runner, "_venv_python", lambda _venv: python)
    runner._prepared_environment_path().write_text(
        json.dumps({"fingerprint": ownership.environment_fingerprint(project, python)}),
        encoding="utf-8",
    )
    runner._verify_prepared_environment()
    (project / "uv.lock").write_text("changed", encoding="utf-8")
    with pytest.raises(RuntimeError, match="environment changed"):
        runner._verify_prepared_environment()


@pytest.mark.parametrize("python_flags", [[], ["-u", "-B"]])
def test_actual_pytest_process_retains_lease_after_launcher_releases(tmp_path, python_flags):
    lock = tmp_path / "run.lock"
    test = tmp_path / "test_owned.py"
    cache = tmp_path / "work" / "pytest-cache"
    test.write_text(
        f"def test_owned(pytestconfig):\n    assert pytestconfig.getini('cache_dir') == {str(cache)!r}\n"
        "    print('ready', flush=True)\n    input()\n",
        encoding="utf-8",
    )
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")
    process = None
    try:
        with ownership.resource_lock(lock, shared=True):
            command = ownership.leased_python_command(
                [sys.executable, *python_flags, "-m", "pytest", "-s", "-q", "-c", str(config), str(test)], "set"
            )
            process = subprocess.Popen(
                command,
                cwd=tmp_path,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={
                    **os.environ,
                    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                    "IJT_RUN_LEASES": json.dumps([str(lock)]),
                    "IJT_ISOLATED_RUN_TMP": str(tmp_path / "work"),
                },
            )
            assert process.stdout is not None
            assert process.stdout.readline().strip() == "ready"
        with pytest.raises(ownership.ResourceInUse):
            with ownership.resource_lock(lock):
                pytest.fail("The actual pytest process must retain its lease")
    finally:
        if process is not None:
            _stop_child(process)
    with ownership.resource_lock(lock):
        pass


@pytest.mark.parametrize("prefix", [["-u"], ["-B", "-u"], ["-X", "utf8", "-u"]])
def test_lease_command_preserves_interpreter_flags_and_pytest_marker_filter(prefix):
    command = ["python", *prefix, "-m", "pytest", "specification_tests", "-m", "not simulation"]
    expected = Path(ownership.__file__).with_name("leased_process.py")
    assert ownership.leased_python_command(command, "set") == [
        "python",
        *prefix,
        "-B",
        str(expected),
        "specification_tests",
        "-m",
        "not simulation",
    ]
    assert ownership.leased_python_command(command, None) == command


@pytest.mark.parametrize("prefix", [["script.py"], ["-c", "print('pytest')"], ["-m", "other_module"]])
def test_lease_command_does_not_rewrite_module_options_in_non_pytest_arguments(prefix):
    command = ["python", *prefix, "-m", "pytest"]
    assert ownership.leased_python_command(command, "set") == command


def test_two_independent_process_lanes_overlap_but_block_environment_mutation(tmp_path):
    first = _lock_child(tmp_path / "test-client.lock", shared=True)
    second = None
    try:
        second = _lock_child(tmp_path / "test-client.lock", shared=True)
        assert first.poll() is None and second.poll() is None
        with pytest.raises(ownership.ResourceInUse):
            with ownership.resource_lock(tmp_path / "test-client.lock"):
                pytest.fail("Preparation must not mutate an environment used by live lanes")
    finally:
        _stop_child(first)
        if second is not None:
            _stop_child(second)


@pytest.mark.parametrize("replacement", ["none", "controller", "environment"])
def test_late_child_validates_handoff_before_importing_tests(tmp_path, replacement):
    environment_lock = tmp_path / "test-client.lock"
    receipt = tmp_path / "prepared.json"
    content = json.dumps({"fingerprint": "unchanged", "generation": "original"})
    receipt.write_text(content, encoding="utf-8")
    with ownership.claim_targets(tmp_path, ("controller",)) as paths:
        tokens = {str(path): path.read_bytes()[1:].decode("ascii") for path in paths}
    marker = tmp_path / "imported.txt"
    test = tmp_path / "test_handoff.py"
    test.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('imported')\ndef test_owned():\n    pass\n",
        encoding="utf-8",
    )
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")
    command = ownership.leased_python_command(
        [sys.executable, "-m", "pytest", "-q", "-c", str(config), str(test)], "set"
    )
    with ExitStack() as owners:
        if replacement == "controller":
            owners.enter_context(ownership.claim_targets(tmp_path, ("controller",)))
        elif replacement == "environment":
            with ownership.resource_lock(environment_lock):
                receipt.write_text(
                    json.dumps({"fingerprint": "unchanged", "generation": "replacement"}),
                    encoding="utf-8",
                )
        result = subprocess.run(
            command,
            cwd=tmp_path,
            env={
                **os.environ,
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "IJT_RUN_LEASES": json.dumps([str(environment_lock), *(str(path) for path in paths)]),
                "IJT_RUN_TARGET_TOKENS": json.dumps(tokens),
                "IJT_RUN_ENVIRONMENT": json.dumps({"path": str(receipt), "content": content}),
            },
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    if replacement == "none":
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.is_file()
    else:
        assert result.returncode != 0
        assert (
            f"The {'controller campaign was replaced' if replacement == 'controller' else 'shared environment changed'}"
            in result.stderr
        )
        assert not marker.exists()


@pytest.fixture
def preparation_project(tmp_path, monkeypatch):
    project = tmp_path / "client"
    project.mkdir()
    for name in ("pyproject.toml", "uv.lock", "python"):
        (project / name).write_text("original", encoding="utf-8")
    monkeypatch.setattr(runner, "_HERE", project)
    monkeypatch.setattr(runner, "_OWNERSHIP_DIR", tmp_path / "locks")
    monkeypatch.setattr(runner, "_venv_python", lambda _venv: project / "python")
    monkeypatch.delenv("SKIP_VENV_INSTALL", raising=False)
    calls: list[str] = []
    monkeypatch.setattr(runner, "_sync_environment", lambda _venv: calls.append("sync"))
    return project, calls


def test_automatic_preparation_syncs_once_then_shares_existing_environment(preparation_project):
    _, calls = preparation_project
    with runner._prepared_environment():
        with runner._prepared_environment():
            assert calls == ["sync"]
    assert calls == ["sync"]
    runner._verify_prepared_environment()


def test_dependency_change_during_active_run_fails_promptly_then_prepares_after_exit(
    preparation_project,
):
    project, calls = preparation_project
    with runner._prepared_environment():
        (project / "uv.lock").write_text("updated", encoding="utf-8")
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="another run is using it"):
            with runner._prepared_environment():
                pytest.fail("An active environment must never be updated")
        assert time.monotonic() - started < 2
        assert calls == ["sync"]
    with runner._prepared_environment():
        assert calls == ["sync", "sync"]


@pytest.mark.parametrize("failure", ["sync-error", "dependency-edit"])
def test_failed_or_raced_preparation_never_creates_a_success_receipt(preparation_project, monkeypatch, failure):
    project, _ = preparation_project

    def sync(_venv):
        if failure == "sync-error":
            raise RuntimeError("sync failed")
        (project / "uv.lock").write_text("changed during setup", encoding="utf-8")

    monkeypatch.setattr(runner, "_sync_environment", sync)
    with pytest.raises(RuntimeError, match="sync failed|changed during preparation"):
        with runner._prepared_environment():
            pytest.fail("Invalid setup must not launch tests")
    assert not runner._prepared_environment_path().exists()


def test_explicit_skip_install_blocks_setup_but_allows_ready_environment(preparation_project, monkeypatch):
    _, calls = preparation_project
    monkeypatch.setenv("SKIP_VENV_INSTALL", "1")
    with pytest.raises(RuntimeError, match="Unset SKIP_VENV_INSTALL"):
        with runner._prepared_environment():
            pytest.fail("The explicit no-install setting must be respected")
    assert calls == []
    monkeypatch.delenv("SKIP_VENV_INSTALL")
    with runner._prepared_environment():
        pass
    monkeypatch.setenv("SKIP_VENV_INSTALL", "1")
    with runner._prepared_environment():
        assert calls == ["sync"]


@pytest.mark.parametrize("command", ["--phase1", "inspect"])
def test_legacy_environment_writer_invalidates_reuse_before_work(preparation_project, monkeypatch, command):
    _, calls = preparation_project
    with runner._prepared_environment():
        pass
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py", command])
    monkeypatch.setattr(runner, "_relaunch_if_needed", lambda: None)

    def legacy_work():
        assert not runner._prepared_environment_path().exists()
        return 0

    monkeypatch.setattr(runner, "main", legacy_work)
    assert runner.entrypoint() == 0
    with runner._prepared_environment():
        assert calls == ["sync", "sync"]


def test_simultaneous_first_processes_prepare_once_and_then_overlap(tmp_path):
    project = tmp_path / "client"
    project.mkdir()
    for name in ("pyproject.toml", "uv.lock", "python"):
        (project / name).write_text("original", encoding="utf-8")
    source = f"""
import os
import sys
import time
from pathlib import Path
sys.path.insert(0, {str(Path(runner.__file__).parent)!r})
import run_all_tests as runner
project = Path(sys.argv[1])
runner._HERE = project
runner._OWNERSHIP_DIR = project / "locks"
runner._venv_python = lambda _venv: project / "python"
os.environ.pop("SKIP_VENV_INSTALL", None)
def sync(_venv):
    with (project / "sync-count.txt").open("a", encoding="utf-8") as log:
        log.write("prepared\\n")
    time.sleep(0.2)
runner._sync_environment = sync
with runner._prepared_environment():
    print("ready", flush=True)
    sys.stdin.readline()
"""
    children = []
    try:
        for _ in range(2):
            children.append(
                subprocess.Popen(
                    [sys.executable, "-B", "-c", source, str(project)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
        for process in children:
            assert process.stdout is not None
            for line in process.stdout:
                if line.strip() == "ready":
                    break
            else:
                pytest.fail("The automatic preparation process did not become ready")
        assert all(process.poll() is None for process in children)
        assert (project / "sync-count.txt").read_text(encoding="utf-8") == "prepared\n"
    finally:
        for process in children:
            _stop_child(process)


def test_later_legacy_start_preserves_archived_lane_reports(tmp_path, monkeypatch):
    results = tmp_path / "test-results"
    archive = results / "runs" / "controller" / "previous-run" / "report.json"
    archive.parent.mkdir(parents=True)
    archive.write_text("retained", encoding="utf-8")
    monkeypatch.setattr(runner, "_RESULTS_DIR", results)
    monkeypatch.setenv("IJT_RUNNER_NO_DELETE", "0")
    runner._prepare_results_dir()
    assert archive.read_text(encoding="utf-8") == "retained"


@pytest.fixture
def retention_lane(tmp_path, monkeypatch):
    here = tmp_path / "client"
    lane = here / "test-results" / "runs" / "controller"
    active = lane / ("f" * 32)
    active.mkdir(parents=True)
    monkeypatch.setattr(runner, "_HERE", here)
    monkeypatch.setenv("IJT_RUNNER_NO_DELETE", "0")
    now = float(int(time.time()))
    monkeypatch.setattr(runner.time, "time", lambda: now)

    def report(number, age, status="passed"):
        directory = lane / f"{number:032x}"
        directory.mkdir(exist_ok=True)
        (directory / "run-state.json").write_text(
            json.dumps({"runner": "ijt-test-client", "status": status}), encoding="utf-8"
        )
        artifacts = directory / "artifacts"
        artifacts.mkdir()
        (artifacts / "report.xlsx").write_bytes(b"evidence")
        locks = lane / ".run-locks"
        locks.mkdir(exist_ok=True)
        (locks / f"{directory.name}.lock").touch()
        for path in [*directory.rglob("*"), directory]:
            os.utime(path, (now - age, now - age))
        return directory

    return active, report


@pytest.mark.parametrize("status", ["passed", "not_passed"])
def test_retention_prunes_only_finished_runs_strictly_older_than_24_hours(retention_lane, status):
    active, report = retention_lane
    old = report(1, 24 * 3600 + 1, status)
    boundary = report(2, 24 * 3600)
    recent = report(3, 3600)
    report((1 << 128) - 1, 3 * 24 * 3600)
    runner._prune_lane_reports(active)
    assert not old.exists()
    assert boundary.exists() and recent.exists() and active.exists()


def test_retention_uses_recent_nested_artifact_not_old_directory_start_time(retention_lane):
    active, report = retention_lane
    directory = report(1, 3 * 24 * 3600)
    report(2, 60)
    artifact = directory / "artifacts" / "report.xlsx"
    os.utime(artifact, (time.time() - 3600, time.time() - 3600))
    runner._prune_lane_reports(active)
    assert directory.exists()


def test_retention_keeps_newest_unlocked_completed_even_when_all_are_old(retention_lane):
    active, report = retention_lane
    oldest = report(1, 4 * 24 * 3600)
    newest_unlocked = report(2, 3 * 24 * 3600)
    live = report(3, 2 * 24 * 3600)
    lock = active.parent / ".run-locks" / f"{live.name}.lock"
    child = _lock_child(lock, shared=True)
    try:
        runner._prune_lane_reports(active)
    finally:
        _stop_child(child)
    assert not oldest.exists()
    assert newest_unlocked.exists() and live.exists()


def test_retention_no_delete_bypasses_all_scanning_and_locking(retention_lane, monkeypatch):
    active, report = retention_lane
    old = report(1, 3 * 24 * 3600)
    report(2, 60)
    monkeypatch.setenv("IJT_RUNNER_NO_DELETE", "1")

    def forbidden(*_args, **_kwargs):
        pytest.fail("No-delete mode must bypass retention entirely")

    monkeypatch.setattr(runner, "resource_lock", forbidden)
    runner._prune_lane_reports(active)
    assert old.exists()


def test_retention_permission_error_warns_and_continues_with_lock_held(retention_lane, monkeypatch, caplog):
    active, report = retention_lane
    blocked = report(1, 5 * 24 * 3600)
    removable = report(2, 4 * 24 * 3600)
    newest = report(3, 3 * 24 * 3600)
    original = runner.shutil.rmtree

    def remove(path):
        lock = active.parent / ".run-locks" / f"{path.name}.lock"
        with pytest.raises(ownership.ResourceInUse):
            with ownership.resource_lock(lock, shared=True):
                pytest.fail("Deletion must retain exclusive report ownership")
        if path == blocked:
            raise PermissionError("Workbook open in Excel")
        original(path)

    monkeypatch.setattr(runner.shutil, "rmtree", remove)
    runner._prune_lane_reports(active)
    assert blocked.exists() and newest.exists() and not removable.exists()
    assert "Workbook open in Excel" in caplog.text


def test_retention_lock_permission_error_preserves_candidate(retention_lane, monkeypatch, caplog):
    active, report = retention_lane
    denied = report(1, 3 * 24 * 3600)
    report(2, 60)
    lock = active.parent / ".run-locks" / f"{denied.name}.lock"
    original = runner.resource_lock

    def claim(path, **kwargs):
        if path == lock:
            raise PermissionError("Ownership cannot be checked")
        return original(path, **kwargs)

    monkeypatch.setattr(runner, "resource_lock", claim)
    runner._prune_lane_reports(active)
    assert denied.exists()
    assert "Ownership cannot be checked" in caplog.text


@pytest.mark.parametrize("state", ["running", "unknown", "malformed"])
def test_retention_preserves_crashed_and_unrecognized_reports(retention_lane, state):
    active, report = retention_lane
    retained = report(1, 3 * 24 * 3600, state)
    report(2, 60)
    marker = retained / "run-state.json"
    if state == "malformed":
        marker.write_text("{", encoding="utf-8")
        old = time.time() - 3 * 24 * 3600
        os.utime(marker, (old, old))
    runner._prune_lane_reports(active)
    assert retained.exists()


def test_retention_never_crosses_lane_or_follows_linked_artifacts(retention_lane, monkeypatch, caplog):
    active, report = retention_lane
    linked = report(1, 3 * 24 * 3600)
    report(2, 60)
    other_lane = active.parent.parent / "other-controller"
    other_lane.mkdir()
    sentinel = other_lane / "report.xlsx"
    sentinel.write_bytes(b"other lane evidence")
    junction = linked / "artifacts"
    original = Path.is_junction
    monkeypatch.setattr(Path, "is_junction", lambda path: path == junction or original(path))
    runner._prune_lane_reports(active)
    assert linked.exists()
    assert sentinel.read_bytes() == b"other lane evidence"
    assert "linked artifact" in caplog.text
