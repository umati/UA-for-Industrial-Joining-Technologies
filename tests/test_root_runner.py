from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from defusedxml import ElementTree as ET


def _load_root_runner():
    root = Path(__file__).resolve().parents[1]
    runner_path = root / "run_all_tests.py"
    spec = importlib.util.spec_from_file_location("ijt_root_run_all_tests", runner_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_runner = _load_root_runner()
_PYTHON_CLIENT_DIRS = ("CONSOLE_DIR", "TEST_CLIENT_DIR", "WEB_CLIENT_DIR", "PERFORMANCE_DIR")
_CI_REPORT_SCRIPT = _runner.REPO_ROOT / "reporting" / "ci_run_summary.py"
_INTEGRATION_REPORT_SCRIPT = _runner.REPO_ROOT / "reporting" / "system_tests_run_summary.py"


def setup_function() -> None:
    _runner._server_smoke_requirements_ready = False


def teardown_function() -> None:
    _runner._server_smoke_requirements_ready = False


@pytest.mark.parametrize("level", [logging.INFO, logging.WARNING, logging.ERROR])
@pytest.mark.parametrize("colour", [False, True])
def test_log_level_labels_have_no_alignment_padding(level, colour):
    record = logging.LogRecord("runner", level, __file__, 1, "message", (), None)
    text = _runner._strip_ansi(_runner._ColourFormatter(colour).format(record))
    assert text.endswith(f"[{logging.getLevelName(level)}] message")


@pytest.mark.parametrize("phase", ["--phase1", "--phase2"])
def test_parallel_target_mode_isolates_both_client_children(monkeypatch, phase):
    monkeypatch.setenv("IJT_ROOT_PARALLEL_TARGETS", "1")
    monkeypatch.delenv("SKIP_VENV_INSTALL", raising=False)
    observed = {}

    def captured(command, **kwargs):
        observed.update(command=command, env=kwargs["env"])
        return 0, "1 passed"

    monkeypatch.setattr(_runner, "_run_captured", captured)
    result = _runner._delegate_to_runner("test-client", _runner.TEST_CLIENT_DIR, [phase], "client")
    assert result.ok
    assert "--isolated-run" in observed["command"]
    assert "--no-auto-install-tools" in observed["command"]
    assert "SKIP_VENV_INSTALL" not in observed["env"]


def test_root_cleanup_preserves_entire_client_workspace_tree(tmp_path, monkeypatch):
    client = tmp_path / "clients" / "TestClient"
    active = client / "tmp" / "runs" / "active" / "keep.txt"
    failed = client / "tmp" / "runs" / "failed" / "keep.txt"
    for file in (active, failed):
        file.parent.mkdir(parents=True)
        file.write_text("diagnostic", encoding="utf-8")
    other_cache = tmp_path / "other" / "__pycache__"
    other_cache.mkdir(parents=True)
    monkeypatch.setattr(_runner, "TEST_CLIENT_DIR", client)
    _runner._cleanup_caches(tmp_path)
    assert active.is_file() and failed.is_file()
    assert not other_cache.exists()


def test_root_cleanup_preserves_console_runner_workspace(tmp_path, monkeypatch):
    console = tmp_path / "clients" / "Console"
    active = console / "tmp" / "runs" / "active" / "keep.txt"
    active.parent.mkdir(parents=True)
    active.write_text("active", encoding="utf-8")
    monkeypatch.setattr(_runner, "CONSOLE_DIR", console)
    _runner._cleanup_caches(tmp_path)
    assert active.read_text(encoding="utf-8") == "active"


@pytest.mark.parametrize(("setting", "expected"), [(None, 900), ("1200", 1200), ("450", 450)])
def test_testclient_static_timeout_honors_suite_override(monkeypatch, setting, expected):
    if setting is None:
        monkeypatch.delenv("IJT_SUITE_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("IJT_SUITE_TIMEOUT", setting)
    calls = []
    monkeypatch.setattr(_runner, "_delegate_to_runner", lambda **kwargs: calls.append(kwargs))
    _runner._suite_testclient_phase1()
    assert calls[0]["timeout"] == expected


def test_ordinary_root_refuses_overlap_before_running_suites(tmp_path, monkeypatch):
    from runner_ownership import resource_lock

    monkeypatch.setattr(_runner, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py"])

    def forbidden():
        pytest.fail("The ordinary root runner must not mutate an active target checkout")

    monkeypatch.setattr(_runner, "main", forbidden)
    with resource_lock(tmp_path / ".state" / "runner-ownership" / "checkout.lock", shared=True):
        assert _runner._owned_main() == 2


def test_parallel_root_shares_target_activity_but_rejects_another_root(tmp_path, monkeypatch):
    from runner_ownership import ResourceInUse, resource_lock

    locks = tmp_path / ".state" / "runner-ownership"
    locks.mkdir(parents=True)
    monkeypatch.setattr(_runner, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py", "--parallel-targets"])

    def check_leases():
        with resource_lock(locks / "checkout.lock", shared=True):
            pass
        with pytest.raises(ResourceInUse), resource_lock(locks / "root.lock"):
            pytest.fail("Only one root campaign may run at a time")
        return 0

    monkeypatch.setattr(_runner, "main", check_leases)
    with resource_lock(locks / "checkout.lock", shared=True):
        assert _runner._owned_main() == 0


def _write_simulator_zip(path: Path, marker: str) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Sim/opcua_ijt_demo_application.exe", marker)


def test_prepare_native_simulator_extracts_newer_zip_once(tmp_path, monkeypatch):
    target = tmp_path / "Sim"
    target.mkdir()
    (target / "stale.txt").write_text("old")
    archive = tmp_path / "sim.zip"
    _write_simulator_zip(archive, "new")
    os.utime(target, (1, 1))

    _runner._prepare_native_simulator(archive, target)

    assert (target / "opcua_ijt_demo_application.exe").read_text() == "new"
    assert not (target / "stale.txt").exists()
    assert [p.name for p in tmp_path.iterdir() if ".extract-" in p.name] == []


def test_prepare_native_simulator_keeps_stamp_current_folder(tmp_path, monkeypatch):
    archive = tmp_path / "sim.zip"
    _write_simulator_zip(archive, "new")
    target = tmp_path / "Sim"
    _runner._prepare_native_simulator(archive, target)
    (target / "keep.txt").write_text("current")

    _runner._prepare_native_simulator(archive, target)

    assert (target / "keep.txt").exists()
    assert (target / "opcua_ijt_demo_application.exe").read_text() == "new"


def test_performance_client_repo_root_is_ijt_clone() -> None:
    """Perf uses `_HERE.parents[2]` (client dir), not file-based parents[3]."""
    perf_runner = _runner.PERFORMANCE_DIR / "run_all_tests.py"
    source = perf_runner.read_text(encoding="utf-8")
    assert "_REPO_ROOT = _HERE.parents[2]" in source
    assert "_HERE.parents[3]" not in source or "would be above the clone" in source
    assert (_runner.PERFORMANCE_DIR.parents[2] / "scripts" / "simulator_extract.py").is_file()
    assert _runner.PERFORMANCE_DIR.parents[2] == _runner.REPO_ROOT


def test_prepare_native_simulator_default_prepares_present_zips(tmp_path, monkeypatch):
    server = tmp_path / "OPC_UA_Servers" / "Release2"
    server.mkdir(parents=True)
    win_zip = server / "OPC_UA_IJT_Server_Simulator.zip"
    with zipfile.ZipFile(win_zip, "w") as zf:
        zf.writestr("OPC_UA_IJT_Server_Simulator/opcua_ijt_demo_application.exe", "win")
    monkeypatch.setattr(_runner, "SERVER_DIR", server)

    _runner._prepare_native_simulator()

    assert (
        server / "OPC_UA_IJT_Server_Simulator" / "opcua_ijt_demo_application.exe"
    ).read_text() == "win"


def test_source_scan_prunes_generated_state_but_keeps_project_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(_runner, "REPO_ROOT", tmp_path)
    client = tmp_path / "OPC_UA_Clients" / "example"
    generated = client / ".state" / "tools" / "python" / "Lib" / "site-packages"
    generated.mkdir(parents=True)
    (generated / "dependency.py").write_text("pass\n", encoding="utf-8")
    build = client / "build" / "lib" / "package"
    build.mkdir(parents=True)
    (build / "generated.py").write_text("pass\n", encoding="utf-8")
    source = client / "src"
    source.mkdir()
    (source / "application.py").write_text("pass\n", encoding="utf-8")
    assert _runner._skip_dir(".state")
    assert not _runner._skip_dir("state")
    assert _runner._skip_dir("build")
    assert _runner._collect_source_files(tmp_path / "OPC_UA_Clients") == [
        "OPC_UA_Clients/example/src/application.py"
    ]


@pytest.mark.parametrize(
    "skipped,ok,exit_code", [(True, True, 1), (False, True, 0), (False, False, 1)]
)
def test_explicit_suite_requires_actual_validation(monkeypatch, skipped, ok, exit_code):
    suite = "server-smoke"
    result = _runner.SuiteResult(suite, ok, skipped=skipped, output="prerequisite unavailable")
    monkeypatch.setitem(
        _runner.SUITE_REGISTRY, suite, replace(_runner.SUITE_REGISTRY[suite], runner=lambda: result)
    )
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py", "--suite", suite])
    monkeypatch.setattr(_runner, "_cleanup_caches", lambda *args: None)
    monkeypatch.setattr(_runner, "_configure_stdio_utf8", lambda: None)
    monkeypatch.setattr(_runner, "_check_tool", lambda *args: True)
    monkeypatch.setattr(_runner, "_find_cmd", lambda *args: None)
    monkeypatch.setattr(_runner, "_write_timing_artifacts", lambda *args: None)
    assert _runner.main() == exit_code


@pytest.mark.parametrize("isolated", ["GITHUB_ACTIONS", "IS_DOCKER"])
def test_root_entrypoint_reuses_isolated_interpreter(tmp_path, monkeypatch, isolated):
    monkeypatch.setattr(_runner, "REPO_ROOT", tmp_path)
    monkeypatch.setenv(isolated, "true")
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py"])
    monkeypatch.setattr(_runner, "main", lambda: 17)
    monkeypatch.setattr(
        _runner,
        "ensure_requirements_environment",
        lambda *args, **kwargs: pytest.fail("no downloads"),
    )
    assert _runner.entrypoint() == 17


def test_root_entrypoint_prepares_and_relaunches_locally(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("IS_DOCKER", raising=False)
    monkeypatch.setattr(_runner, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py", "--phase1"])
    python = tmp_path / "managed-python"
    prepared = []
    monkeypatch.setattr(
        _runner,
        "ensure_requirements_environment",
        lambda *args, **kwargs: prepared.append((args, kwargs)) or python,
    )
    commands = []
    monkeypatch.setattr(
        _runner.subprocess,
        "run",
        lambda command, **kwargs: (
            commands.append((command, kwargs)) or subprocess.CompletedProcess(command, 7)
        ),
    )
    assert _runner.entrypoint() == 7
    assert prepared[0][1]["name"] == "root-tests"
    assert commands[0][0][0] == str(python)
    assert commands[0][0][-1] == "--phase1"
    assert commands[0][1]["cwd"] == tmp_path


def test_root_entrypoint_preparation_failure_is_blocking(tmp_path, monkeypatch):
    monkeypatch.setattr(_runner, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("IS_DOCKER", raising=False)
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py", "--phase1"])
    monkeypatch.setattr(
        _runner,
        "ensure_requirements_environment",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    assert _runner.entrypoint() == 1


def test_cache_cleanup_preserves_managed_tooling(tmp_path):
    protected = tmp_path / ".state" / "tools" / "__pycache__"
    protected.mkdir(parents=True)
    bytecode = protected / "fixture.pyc"
    bytecode.write_bytes(b"tool cache")
    unprotected = tmp_path / "__pycache__"
    unprotected.mkdir()
    (unprotected / "fixture.pyc").write_bytes(b"project cache")
    _runner._cleanup_caches(tmp_path)
    assert bytecode.read_bytes() == b"tool cache"
    assert not unprotected.exists()


def test_python_dependency_security_floors_are_centralized() -> None:
    for name in _PYTHON_CLIENT_DIRS:
        client_dir = getattr(_runner, name)
        pyproject = client_dir / "pyproject.toml"
        assert pyproject.is_file(), f"{client_dir.name}: missing pyproject.toml"
        lock_file = client_dir / "uv.lock"
        assert lock_file.is_file(), f"{client_dir.name}: missing uv.lock"
        lock_data = tomllib.loads(lock_file.read_text(encoding="utf-8"))
        locked_names = {package["name"] for package in lock_data.get("package", [])}
        assert "idna" in locked_names, f"{client_dir.name}: idna must be present in lock"


def test_python_requirement_installs_use_constraints_file() -> None:
    checked_files = [
        _runner.REPO_ROOT / "run_all_tests.py",
        _runner.SERVER_DIR / "run_all_tests.py",
        _runner.CONSOLE_DIR / "run_all_tests.py",
        _runner.CONSOLE_DIR / "setup_client.py",
        _runner.TEST_CLIENT_DIR / "run_all_tests.py",
        _runner.PERFORMANCE_DIR / "run_all_tests.py",
        _runner.WEB_CLIENT_DIR / "run_all_tests.py",
        _runner.WEB_CLIENT_DIR / "setup_project.py",
        _runner.WEB_CLIENT_DIR / "scripts" / "venv_bootstrap.py",
        _runner.WEB_CLIENT_DIR / "Dockerfile",
        _runner.WEB_CLIENT_DIR / "docker-compose.yml",
        _runner.REPO_ROOT / ".github" / "docker" / "ijt-browser-ci" / "Dockerfile",
        _runner.REPO_ROOT / ".github" / "workflows" / "ci.yml",
        _runner.REPO_ROOT / ".github" / "workflows" / "integration.yml",
        _runner.REPO_ROOT / ".github" / "workflows" / "build-browser-ci-image.yml",
    ]
    missing: list[str] = []
    for path in checked_files:
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            stripped = line.strip()
            if (
                stripped.startswith(("_skip(", "result.note =", "log.", "logger.", "print("))
                or "not installed" in stripped
                or "Install:" in stripped
            ):
                continue
            starts_pip_command = (
                stripped.startswith(
                    (
                        "pip install",
                        "python -m pip install",
                        "RUN pip install",
                        "RUN python -m pip install",
                        "&& pip install",
                        "&& python -m pip install",
                    )
                )
                or stripped in {'"pip",', "'pip',"}
                or '"pip", "install"' in stripped
                or "'pip', 'install'" in stripped
            )
            if not starts_pip_command:
                continue
            if stripped in {'"pip",', "'pip',"}:
                block_lines = []
                for command_line in lines[index : index + 20]:
                    block_lines.append(command_line)
                    if command_line.strip().startswith("]"):
                        break
                block = "\n".join(block_lines)
            else:
                block = "\n".join(lines[index : index + 20])
            if "install" not in block:
                continue
            if "-r" not in block and "requirements" not in block and "pip_package" not in block:
                package_names = (
                    "asyncua_spec",
                    "asyncua>=",
                    '"cryptography"',
                    "'cryptography'",
                    '"pyOpenSSL"',
                    "'pyOpenSSL'",
                )
                if not any(token in block for token in package_names):
                    continue
            installs_dependencies = any(
                token in block
                for token in (
                    "requirements.txt",
                    "requirements-dev.txt",
                    '"-r"',
                    "'-r'",
                    "pip_package",
                    "asyncua_spec",
                    "asyncua>=",
                    '"cryptography"',
                    "'cryptography'",
                    '"pyOpenSSL"',
                    "'pyOpenSSL'",
                )
            )
            if (
                installs_dependencies
                and "constraints.txt" not in block
                and "requirements.lock" not in block
                and "PYTHON_CONSTRAINTS" not in block
                and "_pip_constraint_args" not in block
                and "_pip_floor_args" not in block
                and "uv sync" not in block
                and "uv.lock" not in block
                and "tests/requirements.txt" not in block
                and "reporting/requirements.txt" not in block
                and "OPC_UA_Servers/Release2/tests/requirements.txt" not in block
            ):
                rel_path = path.relative_to(_runner.REPO_ROOT)
                missing.append(f"{rel_path}:{index + 1}")

    assert not missing, (
        "Python dependency install surfaces must use repo-wide constraints or uv sync. "
        "Add uv sync --locked or constraints at: " + ", ".join(missing)
    )


def test_every_python_client_has_a_current_lock() -> None:
    """Each Python client gets a generated uv.lock that resolves its dependencies."""
    for name in _PYTHON_CLIENT_DIRS:
        client_dir = getattr(_runner, name)
        lock_file = client_dir / "uv.lock"
        assert lock_file.is_file(), f"{client_dir.name}: missing uv.lock"
        pyproject = client_dir / "pyproject.toml"
        assert pyproject.is_file(), f"{client_dir.name}: missing pyproject.toml"
        scripts_dir = _runner.REPO_ROOT / "scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        from tool_bootstrap import ensure_uv

        uv = shutil.which("uv") or ensure_uv(_runner.REPO_ROOT)
        proc = subprocess.run(
            [uv, "lock", "--check"],
            cwd=client_dir,
            capture_output=True,
            text=True,
            check=False,
        )  # noqa: S603, S607
        assert proc.returncode == 0, f"{client_dir.name}: uv.lock out of date:\n{proc.stderr}"


def test_every_python_client_installs_from_its_lock_in_its_own_venv() -> None:
    """Every client: own .venv_test, uv sync --locked installs, uv.lock checked."""
    for name in _PYTHON_CLIENT_DIRS:
        runner = (getattr(_runner, name) / "run_all_tests.py").read_text(encoding="utf-8")
        assert "uv" in runner and "sync" in runner, f"{name}: runner must sync via uv"
        assert '".venv_test"' in runner and '".venv_ci"' in runner, (
            f"{name}: use .venv_test/.venv_ci"
        )
    for setup in (
        _runner.CONSOLE_DIR / "setup_client.py",
        _runner.WEB_CLIENT_DIR / "setup_project.py",
    ):
        text = setup.read_text(encoding="utf-8")
        assert "uv" in text and "sync" in text, setup.name


def test_python_constraints_have_one_source_and_locks_are_audited() -> None:
    release2 = _runner.REPO_ROOT / "OPC_UA_Clients" / "Release2"
    copies = sorted(p.parent.name for p in release2.glob("*/constraints.txt"))
    assert not copies, f"Duplicate constraints.txt in {copies}; constraints.txt should not exist"
    precommit_all = (_runner.REPO_ROOT / "run_precommit_all.py").read_text(encoding="utf-8")
    assert "_run_python_lock_audit" in precommit_all
    hooks = (_runner.REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert "uv lock --check" in hooks


def test_release2_python_locks_exclude_unpatched_pillow() -> None:
    """Prevent recurrence while allowing a future Pillow release beyond the advisory range."""
    from packaging.version import Version

    release2 = _runner.REPO_ROOT / "OPC_UA_Clients" / "Release2"
    project_files = sorted(release2.glob("*/pyproject.toml"))
    assert project_files, "Release2 must contain Python client manifests"
    lock_files = sorted(release2.glob("*/uv.lock"))
    manifest_clients = {project_file.parent for project_file in project_files}
    lock_clients = {lock_file.parent for lock_file in lock_files}
    assert manifest_clients == lock_clients, (
        "Every Release2 Python client manifest must have one sibling uv.lock; "
        f"missing locks: {[p.name for p in sorted(manifest_clients - lock_clients)]}; "
        f"orphaned locks: {[p.name for p in sorted(lock_clients - manifest_clients)]}"
    )
    for project_file in project_files:
        lock_file = project_file.with_name("uv.lock")
        lock_data = tomllib.loads(lock_file.read_text(encoding="utf-8"))
        pillow_versions = [
            Version(package["version"])
            for package in lock_data.get("package", [])
            if package["name"].lower() == "pillow"
        ]
        assert all(version > Version("13.0.0") for version in pillow_versions), (
            f"{lock_file.relative_to(_runner.REPO_ROOT)}: Pillow <= 13.0.0 is affected; "
            f"locked versions: {pillow_versions}"
        )


def test_python_lock_security_floors_are_enforced() -> None:
    """Verify that all client locks satisfy repo-wide security baseline floors."""
    from packaging.requirements import Requirement
    from packaging.version import Version

    asyncua_direct_pins: set[str] = set()
    for name in _PYTHON_CLIENT_DIRS:
        client_dir = getattr(_runner, name)
        pyproject = tomllib.loads((client_dir / "pyproject.toml").read_text(encoding="utf-8"))
        lock_data = tomllib.loads((client_dir / "uv.lock").read_text(encoding="utf-8"))
        pkgs = {p["name"]: p["version"] for p in lock_data.get("package", [])}
        asyncua_records = [p for p in lock_data.get("package", []) if p["name"] == "asyncua"]
        manifest_constraints = {
            c["name"]: c["specifier"] for c in lock_data.get("manifest", {}).get("constraints", [])
        }
        asyncua_requirements = [
            Requirement(requirement)
            for requirement in pyproject["project"]["dependencies"]
            if Requirement(requirement).name.lower() == "asyncua"
        ]
        assert len(asyncua_requirements) == 1, f"{name}: expected one direct asyncua pin"
        direct_specifiers = list(asyncua_requirements[0].specifier)
        assert (
            len(direct_specifiers) == 1
            and direct_specifiers[0].operator == "=="
            and not direct_specifiers[0].version.endswith(".*")
        ), f"{name}: asyncua must remain exactly pinned"
        direct_pin = direct_specifiers[0]
        asyncua_direct_pins.add(direct_pin.version)
        assert asyncua_records, f"{name}: asyncua must be present in lock"
        assert all(
            Version(package["version"]) >= Version("2.2.0") for package in asyncua_records
        ), f"{name}: asyncua lock entries must meet the 2.2.0 floor"
        assert all(package["version"] == direct_pin.version for package in asyncua_records), (
            f"{name}: asyncua lock entries must match direct pin {direct_pin.version}"
        )
        assert manifest_constraints.get("asyncua") == ">=2.2.0", f"{name}: asyncua constraint"
        assert Version(pkgs["cryptography"]) >= Version("50.0.0"), f"{name}: cryptography floor"
        if "pyopenssl" in pkgs:
            assert Version(pkgs["pyopenssl"]) >= Version("26.4.0"), f"{name}: pyopenssl floor"
        assert Version(pkgs["idna"]) >= Version("3.15"), f"{name}: idna floor"
        assert manifest_constraints.get("cryptography") == ">=50.0.0", (
            f"{name}: cryptography constraint"
        )
        assert manifest_constraints.get("pyopenssl") == ">=26.4.0", f"{name}: pyopenssl constraint"
        assert manifest_constraints.get("idna") == ">=3.15", f"{name}: idna constraint"
    assert len(asyncua_direct_pins) == 1, "All Python clients must use the same asyncua version"
    expected_pin = next(iter(asyncua_direct_pins))
    server_requirements = (
        _runner.REPO_ROOT / "OPC_UA_Servers" / "Release2" / "tests" / "requirements.txt"
    ).read_text(encoding="utf-8")
    assert f"asyncua=={expected_pin}" in server_requirements, (
        "Server smoke-test asyncua pin must match the client pin"
    )


def test_python_clients_share_common_tool_versions() -> None:
    common_tools = {"pytest", "ruff", "mypy", "bandit", "pip-audit"}
    tool_requirements: dict[str, set[str]] = {tool: set() for tool in common_tools}
    tool_lock_versions: dict[str, set[str]] = {tool: set() for tool in common_tools}

    from packaging.requirements import Requirement

    for name in _PYTHON_CLIENT_DIRS:
        pyproject = tomllib.loads(
            (getattr(_runner, name) / "pyproject.toml").read_text(encoding="utf-8")
        )
        requirements = {
            Requirement(raw).name.lower(): raw for raw in pyproject["dependency-groups"]["dev"]
        }
        lock_data = tomllib.loads((getattr(_runner, name) / "uv.lock").read_text(encoding="utf-8"))
        locked_packages = {package["name"]: package["version"] for package in lock_data["package"]}
        for tool in common_tools:
            assert tool in requirements, f"{name}: missing shared development tool {tool}"
            tool_requirements[tool].add(requirements[tool])
            assert tool in locked_packages, f"{name}: missing locked development tool {tool}"
            tool_lock_versions[tool].add(locked_packages[tool])

    drifted = {tool: specs for tool, specs in tool_requirements.items() if len(specs) != 1}
    assert not drifted, f"Python clients must share development tool versions: {drifted}"
    locked_drift = {
        tool: versions for tool, versions in tool_lock_versions.items() if len(versions) != 1
    }
    assert not locked_drift, (
        f"Python clients must resolve common development tools to the same versions: {locked_drift}"
    )


def test_test_client_pyright_resolves_reporting_scripts() -> None:
    pyproject = tomllib.loads(
        (_runner.TEST_CLIENT_DIR / "pyproject.toml").read_text(encoding="utf-8")
    )

    assert "scripts" in pyproject["tool"]["pyright"]["extraPaths"]


def test_negative_service_tests_use_request_helpers() -> None:
    add_nodes_tests = (
        _runner.TEST_CLIENT_DIR / "specification_tests" / "test_joining_system_base.py"
    ).read_text(encoding="utf-8")
    delete_nodes_tests = (
        _runner.TEST_CLIENT_DIR / "specification_tests" / "test_result_management.py"
    ).read_text(encoding="utf-8")

    assert "ua.ExpandedNodeId(ua.NodeId(" not in add_nodes_tests
    assert "uaclient.delete_nodes([" not in delete_nodes_tests


def test_local_ci_mode_uses_isolated_python_client_venvs() -> None:
    root_runner = (_runner.REPO_ROOT / "run_all_tests.py").read_text(encoding="utf-8")
    console_runner = (_runner.CONSOLE_DIR / "run_all_tests.py").read_text(encoding="utf-8")
    test_client_runner = (_runner.TEST_CLIENT_DIR / "run_all_tests.py").read_text(encoding="utf-8")
    web_runner = (_runner.WEB_CLIENT_DIR / "run_all_tests.py").read_text(encoding="utf-8")
    web_setup = (_runner.WEB_CLIENT_DIR / "setup_project.py").read_text(encoding="utf-8")

    for runner_source in (console_runner, test_client_runner, web_runner):
        assert ".venv_ci" in runner_source
        assert "GITHUB_ACTIONS" in runner_source
        assert "_ENV_IS_PRE_ISOLATED" in runner_source

    assert "if not _ENV_IS_PRE_ISOLATED and not _inside_venv()" in web_runner
    assert "if not IS_CI and not IS_DOCKER and not _inside_venv()" not in web_runner
    assert "skip venv relaunch" not in root_runner
    assert "_ENV_IS_PRE_ISOLATED = IS_DOCKER or IS_GITHUB_ACTIONS" in web_setup
    assert "if _ENV_IS_PRE_ISOLATED:" in web_setup


def test_live_clients_use_shared_modern_data_type_loader_only() -> None:
    console_client = (_runner.CONSOLE_DIR / "opcua_client.py").read_text(encoding="utf-8")
    web_connection = (_runner.WEB_CLIENT_DIR / "src" / "python" / "connection.py").read_text(
        encoding="utf-8"
    )
    web_live = (
        _runner.WEB_CLIENT_DIR / "tests" / "python" / "live" / "test_opcua_methods.py"
    ).read_text(encoding="utf-8")
    test_client_conftest = (_runner.TEST_CLIENT_DIR / "conftest.py").read_text(encoding="utf-8")

    assert "await _load_ijt_type_definitions(self.client)" in console_client
    assert "await _load_ijt_type_definitions(self.client)" in web_connection
    assert "await _load_ijt_type_definitions(self.subscription_client)" in web_connection
    assert "await load_ijt_type_definitions(c)" in web_live
    assert "await load_shared_ijt_type_definitions(client)" in test_client_conftest

    for source in (console_client, web_connection, web_live, test_client_conftest):
        assert "load_type_definitions()" not in source


def test_live_clients_do_not_duplicate_modern_loader_calls() -> None:
    """Guard against duplicate ``load_data_type_definitions()`` invocations.

    asyncua's modern loader walks ~200 sequential nodes; calling it twice on
    the same client adds avoidable CI latency.  After the IJT compatibility
    bridge (``_load_ijt_type_definitions``) loads types once per client,
    subsequent standalone ``load_data_type_definitions()`` calls must be
    removed. This contract prevents a regression to the previous duplicate-call
    pattern.
    """
    console_client = (_runner.CONSOLE_DIR / "opcua_client.py").read_text(encoding="utf-8")
    web_connection = (_runner.WEB_CLIENT_DIR / "src" / "python" / "connection.py").read_text(
        encoding="utf-8"
    )
    web_live = (
        _runner.WEB_CLIENT_DIR / "tests" / "python" / "live" / "test_opcua_methods.py"
    ).read_text(encoding="utf-8")
    test_client_conftest = (_runner.TEST_CLIENT_DIR / "conftest.py").read_text(encoding="utf-8")

    # Console runtime: exactly one bridge call (in connect()).  No standalone
    # ``self.client.load_data_type_definitions()`` may remain after the bridge.
    assert console_client.count("_load_ijt_type_definitions(self.client") == 1
    assert "await self.client.load_data_type_definitions()" not in console_client

    # Web runtime: two bridge calls (method client + subscription client),
    # no standalone modern-loader calls on either client.
    assert web_connection.count("await _load_ijt_type_definitions(") == 2
    assert "await asyncio.wait_for(self.client.load_data_type_definitions()" not in web_connection
    stale_subscription_loader = (
        "await asyncio.wait_for(\n"
        "                        self.subscription_client.load_data_type_definitions"
    )
    assert stale_subscription_loader not in web_connection

    # Web live tests use the same shared modern loader as production.
    assert web_live.count("await load_ijt_type_definitions(c)") == 1
    assert "await c.load_data_type_definitions()" not in web_live

    # Test Client conftest invokes the shared loader exactly once.
    assert test_client_conftest.count("await load_shared_ijt_type_definitions(client)") == 1
    assert "await client.load_data_type_definitions()" not in test_client_conftest


def test_opcua_security_jobs_do_not_force_compose_rebuilds() -> None:
    workflow = _runner.REPO_ROOT / ".github" / "workflows" / "integration.yml"
    workflow_text = workflow.read_text(encoding="utf-8")
    import yaml

    workflow_data = yaml.safe_load(workflow_text)
    security_jobs = {
        name: job
        for name, job in workflow_data["jobs"].items()
        if any(
            "run_all_tests.py --opcua-security" in str(step.get("run", ""))
            for step in job.get("steps", [])
        )
    }

    assert 'IJT_DOCKER_COMPOSE_BUILD: "1"' not in workflow_text
    assert {"csharp-client-opcua-security", "console-client-opcua-security"} <= set(security_jobs)
    for job_name, job in security_jobs.items():
        run_steps = [
            step
            for step in job.get("steps", [])
            if "run_all_tests.py --opcua-security" in str(step.get("run", ""))
        ]
        assert run_steps, job_name
        assert all(step.get("env", {}).get("IJT_DOCKER_COMPOSE_BUILD") == "0" for step in run_steps)
    assert "docker compose builds the image once when needed" in workflow_text
    assert "Do not force" in workflow_text


def test_opcua_security_docker_rebuilds_when_linux_zip_is_newer() -> None:
    csharp_fixture = (
        _runner.CSHARP_DIR / "Tests" / "IJT_CSharp_Client.Tests" / "OpcUaServerFixture.cs"
    ).read_text(encoding="utf-8")
    console_fixture = (_runner.CONSOLE_DIR / "tests" / "live" / "conftest.py").read_text(
        encoding="utf-8"
    )
    docker_freshness_source = (_runner.CONSOLE_DIR / "docker_freshness.py").read_text(
        encoding="utf-8"
    )

    assert "ShouldBuildDockerImage(dockerExe, composeDir)" in csharp_fixture
    assert "DockerImageIsMissingOrOlderThanSimulatorZip" in csharp_fixture
    assert "OPC_UA_IJT_Server_Simulator_Linux.zip" in csharp_fixture
    assert "docker image inspect" not in csharp_fixture
    assert 'inspect.StartInfo.ArgumentList.Add("image");' in csharp_fixture
    assert 'inspect.StartInfo.ArgumentList.Add("inspect");' in csharp_fixture
    assert "File.GetLastWriteTimeUtc(zipPath) > imageCreatedUtc.Value.UtcDateTime" in csharp_fixture

    # C# scales compose launch timeout when freshness asks Docker to build.
    # Compose launch timeouts use two named ``--wait-timeout`` budgets
    # (120s warm / 300s cold), so the constants are derived rather than
    # literal magic numbers. The earlier 30s warm WaitForExit was unsafe
    # because the server compose healthcheck alone needs roughly 80s.
    assert "DockerComposeWarmWaitTimeoutSeconds = 120" in csharp_fixture
    assert "DockerComposeColdWaitTimeoutSeconds = 300" in csharp_fixture
    assert (
        "DockerComposeCachedUpTimeoutMs = (DockerComposeWarmWaitTimeoutSeconds + 30) * 1000"
        in csharp_fixture
    )
    assert (
        "DockerComposeBuildUpTimeoutMs = (DockerComposeColdWaitTimeoutSeconds + 60) * 1000"
        in csharp_fixture
    )
    assert "var timeoutMs = DockerComposeUpTimeoutMs(wantsBuild);" in csharp_fixture
    assert "if (!r.WaitForExit(timeoutMs))" in csharp_fixture
    assert "KillProcessTree(r);" in csharp_fixture
    assert "r.BeginOutputReadLine();" in csharp_fixture
    assert "r.BeginErrorReadLine();" in csharp_fixture
    # The unsafe 30s WaitForExit happy-path is forbidden.
    assert "r.WaitForExit(30_000);\n            if (r.ExitCode == 0)" not in csharp_fixture
    # Compose ``--wait`` must be wired into the launch invocation.
    assert 'startInfo.ArgumentList.Add("--wait");' in csharp_fixture

    # Console fixture delegates to the shared, dependency-free helper module
    # so this regression test never has to import cryptography / asyncua.
    assert "_should_build_docker_image(docker)" in console_fixture
    assert "_SERVER_LINUX_ZIP = _SERVER_RELEASE2 /" in console_fixture
    assert '"OPC_UA_IJT_Server_Simulator_Linux.zip"' in console_fixture
    assert "from docker_freshness import is_image_stale" in console_fixture
    assert "is_image_stale(" in console_fixture

    # Helper module owns the actual Docker freshness contract.
    assert "def parse_docker_created_timestamp(value: str)" in docker_freshness_source
    assert "def is_image_stale(" in docker_freshness_source
    assert "reference_path.stat().st_mtime > image_created" in docker_freshness_source
    assert '[docker_exe, "image", "inspect", image, "--format", "{{.Created}}"]' in (
        docker_freshness_source
    )


def test_console_docker_created_timestamp_parses_nanosecond_precision() -> None:
    module = _load_runner_at(
        "OPC_UA_Clients/Release2/IJT_Console_Client/docker_freshness.py",
        "ijt_console_docker_freshness",
    )

    timestamp = module.parse_docker_created_timestamp("2026-05-21T13:41:19.204798168Z")

    assert timestamp is not None
    assert timestamp > 0
    assert module.parse_docker_created_timestamp("") is None
    assert module.parse_docker_created_timestamp("not-a-timestamp") is None


def test_managed_console_opcua_security_does_not_reuse_stale_server_port() -> None:
    fixture_source = (_runner.CONSOLE_DIR / "tests" / "live" / "conftest.py").read_text(
        encoding="utf-8"
    )

    assert "def _isolated_server_requested()" in fixture_source
    assert "IJT_OPCUA_SECURITY_TARGET" in fixture_source
    assert "def _stop_docker_containers_publishing_port(port: int)" in fixture_source
    assert "def _kill_process_on_port(port: int)" in fixture_source
    assert "_stop_docker_containers_publishing_port(port)" in fixture_source
    assert "if isolated_server and _port_open(host, port):" in fixture_source
    assert "_kill_process_on_port(port)" in fixture_source
    assert "could not be cleared for an isolated managed run" in fixture_source


def test_csharp_fixture_clears_docker_port_before_native_kill() -> None:
    fixture_source = (
        _runner.CSHARP_DIR / "Tests" / "IJT_CSharp_Client.Tests" / "OpcUaServerFixture.cs"
    ).read_text(encoding="utf-8")

    assert "StopDockerContainersPublishingPort(port)" in fixture_source
    assert "FindDockerExecutable()" in fixture_source
    assert 'FindInPath("docker.exe")' in fixture_source
    assert "ps --filter publish={port}" in fixture_source
    assert 'Environment.GetEnvironmentVariable("IJT_OPCUA_SECURITY_SUT")' in fixture_source
    assert '"linux"' in fixture_source


def test_dotnet_runners_disable_worker_reuse() -> None:
    csharp_runner = (_runner.CSHARP_DIR / "run_all_tests.py").read_text(encoding="utf-8")
    root_runner = (_runner.REPO_ROOT / "run_all_tests.py").read_text(encoding="utf-8")

    for source in (root_runner, csharp_runner):
        assert "MSBUILDDISABLENODEREUSE" in source
        assert "UseSharedCompilation" in source


def test_parse_suite_counts_keeps_failed_pytest_counts() -> None:
    output = "======================= 2 failed, 795 passed in 22.26s ========================"

    assert _runner._parse_suite_counts(output) == "2 failed, 795 passed"


def test_parse_suite_counts_keeps_skipped_pytest_counts() -> None:
    output = "================= 713 passed, 140 skipped in 88.01s (0:01:28) ================="

    assert _runner._parse_suite_counts(output) == "713 passed, 140 skipped"


def test_parse_suite_counts_keeps_web_python_and_js_counts() -> None:
    output = """
    ============================ 707 passed in 48.90s =============================
     Test Files  32 passed (32)
          Tests  634 passed (634)
    """

    assert _runner._parse_suite_counts(output) == "707 passed (py), 634 passed (js)"


def test_parse_suite_counts_handles_static_check_summary() -> None:
    output = "Result: PASS   Checks: 7 passed, 0 failed, 2 skipped"

    assert _runner._parse_suite_counts(output) == "7 passed, 2 skipped"


def test_parse_suite_counts_handles_fraction_smoke_summary() -> None:
    output = "  10/10 passed"

    assert _runner._parse_suite_counts(output) == "10 passed"


def test_parse_suite_counts_handles_playwright_failure_summary() -> None:
    output = """
      1 failed
        [chromium] › tests/e2e/features.spec.ts:12:1 › feature flow
      64 passed (2.0m)
    """

    assert _runner._parse_suite_counts(output) == "1 failed, 64 passed"


def test_parse_suite_counts_handles_ansi_playwright_summary() -> None:
    output = "\x1b[32m  65 passed\x1b[39m (2.0m)"

    assert _runner._parse_suite_counts(output) == "65 passed"


def test_parse_suite_counts_handles_single_child_runner_check() -> None:
    output = """
    TEST SUMMARY
    =================================================================
      [PASS]  docker-smoke                        exit=0  14.5s

      Total time: 24.0s
      ALL TESTS PASSED
    """

    assert _runner._parse_suite_counts(output) == "1 check passed"


def test_parse_suite_counts_handles_multiple_child_runner_checks() -> None:
    output = """
    TEST SUMMARY
    =================================================================
      [PASS]  pip-install                         exit=0  0.2s
      [PASS]  playwright-install                  exit=0  0.4s
      [PASS]  playwright-features                 exit=0  122.6s
    """

    assert _runner._parse_suite_counts(output) == "3 checks passed"


def test_parse_suite_counts_handles_mixed_child_runner_checks() -> None:
    output = """
    TEST SUMMARY
    =================================================================
      [PASS]  pip-install                         exit=0  0.2s
      [FAIL]  docker-smoke                        exit=1  14.5s
      [PASS]  docker-cleanup                      exit=0  1.0s
    """

    assert _runner._parse_suite_counts(output) == "2 checks passed, 1 check failed"


def test_parse_suite_coverage_reads_real_sub_runner_output() -> None:
    cs_out = "[PHASE 1] Coverage ................... PASS (98.6% (threshold: 95%))"
    assert _runner._parse_suite_coverage(cs_out) == "98.6%"

    node_out = (
        "[PHASE 1] Coverage ...... PASS (99.4% lines (floor: 95%, goal: 100%) — advisory/non-gated)"
    )
    assert _runner._parse_suite_coverage(node_out) == "99.4%"

    pytest_out = "Required test coverage of 95.0% reached. Total coverage: 99.60%"
    assert _runner._parse_suite_coverage(pytest_out) == "99.6%"

    note_out = "[PHASE 1] pytest unit .... PASS (54.3s)  (650 passed in 48.31s; coverage 99.6%)"
    assert _runner._parse_suite_coverage(note_out) == "99.6%"

    vitest_out = "Statements   : 99.12% ( 4300/4338 )\nLines        : 99.91% ( 4321/4325 )"
    assert _runner._parse_suite_coverage(vitest_out) == "99.9%"


def test_parse_suite_coverage_ignores_unrelated_percentages() -> None:
    # Per-file pytest-cov rows and a TOTAL row are not the gated figure the sub-runner reports.
    assert _runner._parse_suite_coverage("TOTAL   1457   0   100%") is None
    assert _runner._parse_suite_coverage("Ran 5 tests in 0.12s\nOK") is None
    assert _runner._parse_suite_coverage("threshold: 95%") is None


def test_count_tests_from_detail_sums_only_test_outcomes() -> None:
    detail = "707 passed (py), 634 passed (js), 2 warnings, 1 deselected"

    assert _runner._count_tests_from_detail(detail) == 1341
    assert _runner._count_tests_from_detail("151 passed; 100.0% coverage") == 151
    assert _runner._count_tests_from_detail("945 passed; 98.6% coverage") == 945


def test_clarify_suite_counts_explains_optional_and_excluded_cases() -> None:
    assert (
        _runner._clarify_suite_counts("server-static", "9 passed, 4 skipped")
        == "9 checks passed; 4 optional checks skipped"
    )
    assert (
        _runner._clarify_suite_counts("console-client-live", "18 passed, 39 deselected")
        == "18 passed; 39 security cases excluded"
    )
    assert _runner._clarify_suite_counts("web-client-static-python", "858 passed") == "858 passed"
    assert _runner._clarify_suite_counts("web-client-static-js", "909 passed") == "909 passed"


def test_check_counts_do_not_contribute_to_test_totals() -> None:
    assert _runner._count_tests_from_detail("1 check passed") == 0
    assert not _runner._test_outcome_counts_from_detail("2 checks passed, 1 check failed")


def test_count_tests_from_results_ignores_non_test_notes() -> None:
    results = [
        _runner.SuiteResult(
            "repo-static-gitignore-check",
            True,
            notes=["586 source files checked"],
        ),
        _runner.SuiteResult("web-client-static", True, counts="707 passed (py), 634 passed (js)"),
        _runner.SuiteResult("web-client-e2e-features", False, counts="1 failed, 64 passed"),
    ]

    assert _runner._count_tests_from_results(results) == 1406


def test_total_test_outcomes_show_pass_fail_skip_breakdown() -> None:
    results = [
        _runner.SuiteResult("web-client-static", True, counts="707 passed (py), 634 passed (js)"),
        _runner.SuiteResult("web-client-e2e-features", False, counts="1 failed, 64 passed"),
        _runner.SuiteResult(
            "test-client-live-specification-tests", True, counts="713 passed, 140 skipped"
        ),
    ]

    totals = _runner._test_outcome_counts_from_results(results)

    assert _runner._format_total_test_outcomes(totals) == (
        "2,259 total tests; 2,118 passed, 1 failed, 0 errors, 140 skipped"
    )


def test_root_runner_writes_timing_artifacts(monkeypatch, tmp_path: Path) -> None:
    scratch = tmp_path / "root-runner-timing-unit"
    monkeypatch.setattr(_runner, "ROOT", scratch)
    result = _runner.SuiteResult(
        "repo-static-gitignore-check",
        True,
        duration=1.25,
        notes=["ok"],
    )

    _runner._write_timing_artifacts([result], 2.5, "suite:repo-static-gitignore-check")

    aggregate_path = scratch / "test-results" / "timing" / "timing-aggregate.json"
    per_job_path = scratch / "test-results" / "timing" / "jobs" / "01-local-root-runner.json"
    payload = json.loads(aggregate_path.read_text(encoding="utf-8"))
    per_job = json.loads(per_job_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["source"]["mode"] == "suite:repo-static-gitignore-check"
    assert payload["jobs"][0]["stages"][0]["name"] == "repo-static-gitignore-check"
    assert per_job["jobs"][0]["name"] == "Local Root Runner"


def test_suite_ids_match_naming_pattern() -> None:
    suite_id_pattern = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)+$")
    focus_pattern = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
    components = tuple(
        sorted(
            (
                "repo",
                "server",
                "csharp-client",
                "console-client",
                "node-client",
                "web-client",
                "test-client",
                "performance-client",
            ),
            key=len,
            reverse=True,
        )
    )
    tier_phrases = tuple(
        sorted(
            (
                "static",
                "live",
                "performance",
                "e2e",
                "smoke",
                "docker-smoke",
                "docker-unit",
                "opcua-security",
                "compatibility-smoke",
                "linux-package-smoke",
            ),
            key=len,
            reverse=True,
        )
    )

    def parse_suite_id(suite_id: str) -> tuple[str, str, str]:
        component = next(
            (candidate for candidate in components if suite_id.startswith(f"{candidate}-")),
            None,
        )
        assert component is not None, suite_id

        rest = suite_id[len(component) + 1 :]
        tier = next(
            (
                candidate
                for candidate in tier_phrases
                if rest == candidate or rest.startswith(f"{candidate}-")
            ),
            None,
        )
        assert tier is not None, suite_id

        focus = "" if rest == tier else rest[len(tier) + 1 :]
        return component, tier, focus

    assert parse_suite_id("web-client-e2e-smoke") == ("web-client", "e2e", "smoke")
    assert parse_suite_id("web-client-docker-unit") == (
        "web-client",
        "docker-unit",
        "",
    )
    assert parse_suite_id("web-client-docker-smoke") == (
        "web-client",
        "docker-smoke",
        "",
    )
    assert parse_suite_id("web-client-compatibility-smoke") == (
        "web-client",
        "compatibility-smoke",
        "",
    )
    assert parse_suite_id("server-linux-package-smoke") == (
        "server",
        "linux-package-smoke",
        "",
    )
    assert parse_suite_id("server-smoke") == ("server", "smoke", "")

    expected_components = {
        "repo",
        "server",
        "csharp-client",
        "console-client",
        "node-client",
        "web-client",
        "test-client",
        "performance-client",
    }
    expected_tiers = {
        "static",
        "live",
        "performance",
        "e2e",
        "smoke",
        "docker-unit",
        "docker-smoke",
        "opcua-security",
        "compatibility-smoke",
        "linux-package-smoke",
    }

    for suite_id, spec in _runner.SUITE_REGISTRY.items():
        assert suite_id == spec.id
        assert suite_id_pattern.fullmatch(suite_id)

        component, tier, focus = parse_suite_id(suite_id)
        assert component in expected_components
        assert tier in expected_tiers
        if focus:
            assert focus_pattern.fullmatch(focus), suite_id


def test_suite_groups_are_known_enum_values() -> None:
    assert {group.value for group in _runner.SuiteGroup} == {
        "repo-checks",
        "phase1-static",
        "phase1-performance",
        "phase2-live",
        "phase2-package",
        "phase2-opcua-security",
        "phase2-web-live",
        "phase2-web-compatibility",
    }
    assert all(
        isinstance(spec.group, _runner.SuiteGroup) for spec in _runner.SUITE_REGISTRY.values()
    )


def test_suite_registry_has_no_duplicate_ids() -> None:
    required_suite_ids = {
        "repo-static-gitignore-check",
        "repo-static-markdown-leak-check",
        "repo-static-root-tests",
        "server-static",
        "node-client-static",
        "test-client-static",
        "console-client-static",
        "web-client-static-python",
        "web-client-static-js",
        "web-client-performance",
        "csharp-client-static",
        "server-smoke",
        "server-linux-package-smoke",
        "csharp-client-live",
        "console-client-live",
        "csharp-client-opcua-security-windows",
        "csharp-client-opcua-security-linux",
        "console-client-opcua-security-windows",
        "console-client-opcua-security-linux",
        "test-client-live-specification-tests",
        "web-client-live-opcua-direct",
        "web-client-live-websocket-api",
        "web-client-live-websocket-connection",
        "web-client-e2e-smoke",
        "web-client-e2e-features",
        "web-client-e2e-regression",
        "web-client-docker-unit",
        "web-client-docker-smoke",
        "web-client-compatibility-smoke",
    }
    registered_ids = set(_runner.SUITE_REGISTRY)

    assert required_suite_ids <= registered_ids
    assert len(registered_ids) == len(_runner.SUITE_REGISTRY)
    assert all(
        suite_id and suite_id == spec.id for suite_id, spec in _runner.SUITE_REGISTRY.items()
    )


def test_private_envelope_performance_suite_requires_private_module(monkeypatch, tmp_path) -> None:
    performance_test = tmp_path / "automatic-stepwise-performance.test.mjs"
    monkeypatch.setattr(_runner, "_PRIVATE_ENVELOPE_PERFORMANCE_TEST", performance_test)
    monkeypatch.setenv("IJT_PRIVATE_MODULES", "auto")

    assert _runner.phase1_performance_specs() == {}

    performance_test.write_text("export {}\n", encoding="utf-8")
    assert set(_runner.phase1_performance_specs()) == {"web-client-performance"}
    assert (
        _runner.SUITE_REGISTRY["web-client-performance"].display_name
        == "Web Client - Private Envelope Performance (Isolated)"
    )

    monkeypatch.setenv("IJT_PRIVATE_MODULES", "skip")
    assert _runner.phase1_performance_specs() == {}


def test_workflow_matrix_uses_only_known_suite_ids() -> None:
    import yaml

    workflow_path = _runner.REPO_ROOT / ".github" / "workflows" / "integration.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    known_suite_ids = set(_runner.SUITE_REGISTRY)
    referenced_suite_ids: list[str] = []

    for job_name, job in workflow.get("jobs", {}).items():
        steps = job.get("steps", [])
        for step in steps:
            run = step.get("run") if isinstance(step, dict) else None
            if not isinstance(run, str) or "--suite" not in run:
                continue

            referenced_suite_ids.extend(re.findall(r"--suite\s+[\"']?([a-z][a-z0-9-]+)[\"']?", run))

            if "matrix.suite" in run:
                matrix = job.get("strategy", {}).get("matrix", {})
                matrix_suite_ids: list[str] = []
                if isinstance(matrix.get("suite"), list):
                    matrix_suite_ids.extend(matrix["suite"])
                for entry in matrix.get("include", []):
                    if isinstance(entry, dict) and isinstance(entry.get("suite"), str):
                        matrix_suite_ids.append(entry["suite"])
                assert matrix_suite_ids, f"{job_name} uses matrix.suite without suite values"
                referenced_suite_ids.extend(matrix_suite_ids)

    assert referenced_suite_ids
    assert set(referenced_suite_ids) <= known_suite_ids


def test_unknown_legacy_suite_id_prints_slice1_guidance(capsys) -> None:
    parser = _runner._build_parser()
    args = parser.parse_args(["--suite", "webclient-live-e2e-features"])

    with pytest.raises(SystemExit) as excinfo:
        _runner._validate_suite_arg(parser, args)

    assert excinfo.value.code == 2
    stderr = capsys.readouterr().err
    assert "unknown suite: webclient-live-e2e-features" in stderr
    assert _runner.SUITE_RENAMED_GUIDANCE in stderr


def _load_runner_at(relative_path: str, module_name: str):
    root = Path(__file__).resolve().parents[1]
    runner_path = root / relative_path
    spec = importlib.util.spec_from_file_location(module_name, runner_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_RUNNER_PATHS = [
    ("OPC_UA_Clients/Release1/IJT_Node_Client/run_all_tests.py", "ijt_node_runner"),
    ("OPC_UA_Clients/Release2/IJT_CSharp_Client/run_all_tests.py", "ijt_csharp_runner"),
    ("OPC_UA_Clients/Release2/IJT_Console_Client/run_all_tests.py", "ijt_console_runner"),
    ("OPC_UA_Clients/Release2/IJT_Test_Client/run_all_tests.py", "ijt_test_client_runner"),
    ("OPC_UA_Clients/Release2/IJT_Web_Client/run_all_tests.py", "ijt_web_client_runner"),
    ("OPC_UA_Servers/Release2/run_all_tests.py", "ijt_server_runner"),
]


def test_zizmor_rc13_medium_findings_is_pass() -> None:
    result = _runner._parse_zizmor_output(
        '[{"determinations":{"severity":"Medium"}},{"determinations":{"severity":"Medium"}}]',
        13,
    )
    assert result.status == "PASS"
    assert result.detail == "2 finding(s), none high/critical"


def test_zizmor_rc13_high_finding_is_fail() -> None:
    result = _runner._parse_zizmor_output('[{"determinations":{"severity":"High"}}]', 13)
    assert result.status == "FAIL"
    assert result.detail == "1 high/critical finding(s)"


def test_zizmor_rc14_medium_findings_is_pass() -> None:
    result = _runner._parse_zizmor_output(
        '[{"determinations":{"severity":"Medium"}}]',
        14,
    )
    assert result.status == "PASS"
    assert result.detail == "1 finding(s), none high/critical"


def test_zizmor_rc14_high_finding_is_fail() -> None:
    result = _runner._parse_zizmor_output('[{"determinations":{"severity":"High"}}]', 14)
    assert result.status == "FAIL"
    assert result.detail == "1 high/critical finding(s)"


def test_zizmor_parseable_json_fails_on_high_regardless_of_rc() -> None:
    result = _runner._parse_zizmor_output('[{"determinations":{"severity":"Critical"}}]', 1)
    assert result.status == "FAIL"
    assert result.detail == "1 high/critical finding(s)"


def test_zizmor_rc1_tool_error_is_fail() -> None:
    result = _runner._parse_zizmor_output("", 1, stderr="boom stderr detail")
    assert result.status == "FAIL"
    assert "exit 1" in result.detail
    assert "boom stderr detail" in result.detail


def test_zizmor_non_list_json_is_fail() -> None:
    non_list_payload = '{"results":[{"determinations":{"severity":"High"}}]}'
    result = _runner._parse_zizmor_output(non_list_payload, 13)
    assert result.status == "FAIL"
    assert "unparseable" in result.detail


def test_zizmor_empty_stdout_with_findings_exit_is_fail() -> None:
    result = _runner._parse_zizmor_output("", 13)
    assert result.status == "FAIL"
    assert "empty stdout" in result.detail


def test_zizmor_invalid_json_is_fail() -> None:
    result = _runner._parse_zizmor_output("not-json", 2, stderr="parse blew up")
    assert result.status == "FAIL"
    assert "unparseable" in result.detail


def test_zizmor_non_object_finding_is_fail() -> None:
    result = _runner._parse_zizmor_output("[1, 2]", 0)
    assert result.status == "FAIL"
    assert "unparseable" in result.detail


def test_zizmor_high_finding_wins_over_malformed_sibling() -> None:
    payload = '[{"determinations":{"severity":"High"}}, 1]'
    result = _runner._parse_zizmor_output(payload, 14)
    assert result.status == "FAIL"
    assert "high/critical" in result.detail


def test_zizmor_clean_run_is_zero_findings_pass() -> None:
    result = _runner._parse_zizmor_output("", 0)
    assert result.status == "PASS"
    assert result.detail == "0 finding(s), none high/critical"


def test_zizmor_parseable_empty_list_with_error_rc_is_fail() -> None:
    result = _runner._parse_zizmor_output("[]", 1, stderr="online audit failed")
    assert result.status == "FAIL"
    assert "despite parseable output" in result.detail
    assert "online audit failed" in result.detail


def test_root_has_current_uv_lock_with_zizmor() -> None:
    """Root is a uv project: uv.lock present, current, and pins zizmor for the runner."""
    lock_file = _runner.REPO_ROOT / "uv.lock"
    pyproject = _runner.REPO_ROOT / "pyproject.toml"
    assert lock_file.is_file(), "repo root missing uv.lock"
    assert pyproject.is_file()
    pyproject_text = pyproject.read_text(encoding="utf-8")
    pin = _runner.read_pyproject_dependency_pin(pyproject_text, _runner.ZIZMOR_PYPI_PACKAGE)
    assert pin, "root pyproject must pin zizmor==X.Y.Z"
    for tool in _runner.ROOT_REQUIRED_DEV_CLIS:
        tool_pin = _runner.read_pyproject_dependency_pin(pyproject_text, tool)
        assert tool_pin, f"root pyproject must pin {tool}==X.Y.Z for ROOT_REQUIRED_DEV_CLIS"
    lock_data = tomllib.loads(lock_file.read_text(encoding="utf-8"))
    zizmor_pkgs = [pkg for pkg in lock_data.get("package", []) if pkg.get("name") == "zizmor"]
    assert zizmor_pkgs, "uv.lock missing zizmor package"
    assert zizmor_pkgs[0].get("version") == pin, (
        f"uv.lock zizmor version {zizmor_pkgs[0].get('version')} drifts from pin {pin}"
    )
    scripts_dir = _runner.REPO_ROOT / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    from tool_bootstrap import ensure_uv

    uv = shutil.which("uv") or ensure_uv(_runner.REPO_ROOT)
    proc = subprocess.run(
        [uv, "lock", "--check"],
        cwd=_runner.REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"root uv.lock out of date:\n{proc.stderr}"


def test_zizmor_pypi_pin_matches_precommit_rev() -> None:
    """Root zizmor==X.Y.Z must match .pre-commit-config.yaml zizmor-pre-commit rev vX.Y.Z."""
    pyproject = (_runner.REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    precommit = (_runner.REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    pin = _runner.read_pyproject_dependency_pin(pyproject, _runner.ZIZMOR_PYPI_PACKAGE)
    rev = _runner.read_precommit_github_rev(precommit, _runner.ZIZMOR_PRECOMMIT_GITHUB_REPO)
    assert pin, "root pyproject.toml must contain zizmor==X.Y.Z"
    assert rev, "pre-commit must pin zizmorcore/zizmor-pre-commit rev vX.Y.Z"
    assert pin == rev, f"zizmor lockstep drift: pyproject=={pin} vs pre-commit v{rev}"


def test_zizmor_ci_action_version_matches_pypi_pin() -> None:
    """ci.yml zizmor-action `version:` input must match root zizmor==X.Y.Z."""
    import yaml

    pin = _runner.read_pyproject_dependency_pin(
        (_runner.REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"),
        _runner.ZIZMOR_PYPI_PACKAGE,
    )
    assert pin
    ci = yaml.safe_load(
        (_runner.REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    zizmor_job = ci["jobs"]["zizmor"]
    versions = [
        step.get("with", {}).get("version")
        for step in zizmor_job["steps"]
        if isinstance(step.get("uses"), str) and "zizmorcore/zizmor-action@" in step["uses"]
    ]
    assert versions, "ci.yml zizmor job must use zizmor-action with version:"
    assert versions[0] == pin, f"CI zizmor-action version={versions[0]} drifts from root pin {pin}"


def test_zizmor_precommit_hook_matches_severity_and_offline_policy() -> None:
    import yaml

    config = yaml.safe_load(
        (_runner.REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    zizmor_repo = next(
        repo
        for repo in config["repos"]
        if repo.get("repo") == "https://github.com/zizmorcore/zizmor-pre-commit"
    )
    hook = next(h for h in zizmor_repo["hooks"] if h["id"] == "zizmor")
    assert "--min-severity=high" in hook["args"]
    assert "--offline" in hook["args"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('    "zizmor==1.30.1",  # note\n', "1.30.1"),
        ("dependencies = []\n", None),
        ('dev = ["zizmor==1.30.1"]\n', None),  # must be its own quoted line
        ('    "zizmor>=1.30.1",\n', None),
        ('    "zizmor==1.30.1rc1",\n', None),
    ],
)
def test_read_pyproject_dependency_pin_cases(text: str, expected: str | None) -> None:
    assert _runner.read_pyproject_dependency_pin(text, "zizmor") == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "  - repo: https://github.com/zizmorcore/zizmor-pre-commit\n    rev: v1.30.1\n",
            "1.30.1",
        ),
        (
            "  - repo: https://github.com/zizmorcore/zizmor-pre-commit\n    rev: v1.30.1  # note\n",
            "1.30.1",
        ),
        (
            "# - repo: https://github.com/zizmorcore/zizmor-pre-commit\n"
            "#   rev: v9.9.9\n"
            "  - repo: https://github.com/other/tool\n  rev: v9.9.9\n",
            None,
        ),
        (
            "  - repo: https://github.com/zizmorcore/zizmor-pre-commit\n"
            "    # comment\n    rev: v1.30.1\n",
            None,
        ),
        (
            "  - repo: https://github.com/zizmorcore/zizmor-pre-commit\n    rev: 1.30.1\n",
            None,
        ),
        (
            "  - repo: https://github.com/zizmorcore/zizmor-pre-commit\n"
            "    rev: abcdef0123456789abcdef0123456789abcdef01\n",
            None,
        ),
    ],
)
def test_read_precommit_github_rev_cases(text: str, expected: str | None) -> None:
    assert _runner.read_precommit_github_rev(text, "zizmorcore/zizmor-pre-commit") == expected


def test_root_venv_dir_is_repo_root_dotvenv() -> None:
    assert _runner._root_venv_dir() == _runner.ROOT / ".venv"


def test_root_cli_bin_and_missing_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    venv = tmp_path / ".venv"
    monkeypatch.setattr(sys, "platform", "win32")
    assert _runner._root_cli_bin(venv, "zizmor") == venv / "Scripts" / "zizmor.exe"
    monkeypatch.setattr(sys, "platform", "linux")
    assert _runner._root_cli_bin(venv, "zizmor") == venv / "bin" / "zizmor"
    monkeypatch.setattr(_runner, "ROOT_CLI_EXECUTABLES", {"zizmor": "zizmor-cli"})
    assert _runner._root_cli_bin(venv, "zizmor") == venv / "bin" / "zizmor-cli"
    monkeypatch.setattr(_runner, "ROOT_CLI_EXECUTABLES", {})
    monkeypatch.setattr(sys, "platform", "win32")
    scripts = venv / "Scripts"
    scripts.mkdir(parents=True)
    assert _runner._missing_root_clis(venv, ("zizmor",)) == ["zizmor"]
    tool = _runner._root_cli_bin(venv, "zizmor")
    tool.write_text("", encoding="utf-8")
    assert _runner._missing_root_clis(venv, ("zizmor",)) == []
    assert _runner._zizmor_bin_in_venv(venv) == tool


def test_ensure_root_venv_skip_install_requires_existing_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    venv = tmp_path / ".venv"
    monkeypatch.setattr(_runner, "_root_venv_dir", lambda: venv)
    monkeypatch.setenv("SKIP_VENV_INSTALL", "1")
    uv_calls: list[object] = []

    def _uv_boom(*_a, **_k):  # noqa: ANN001
        uv_calls.append(1)
        raise AssertionError("uv must not run when CLI missing under SKIP_VENV_INSTALL")

    monkeypatch.setattr(_runner, "ensure_uv", lambda _root: "uv")
    monkeypatch.setattr(_runner.subprocess, "run", _uv_boom)
    with pytest.raises(RuntimeError, match="SKIP_VENV_INSTALL=1"):
        _runner._ensure_root_venv()
    assert uv_calls == []

    scripts = venv / ("Scripts" if sys.platform == "win32" else "bin")
    scripts.mkdir(parents=True)
    _runner._zizmor_bin_in_venv(venv).write_text("", encoding="utf-8")

    class _CheckOk:
        returncode = 0
        stderr = ""
        stdout = ""

    def _run_check(cmd, **kwargs):  # noqa: ANN001
        uv_calls.append(list(cmd))
        assert "--check" in cmd
        assert "--python" in cmd
        return _CheckOk()

    monkeypatch.setattr(_runner.subprocess, "run", _run_check)
    assert _runner._ensure_root_venv() == venv
    assert uv_calls and "--check" in uv_calls[-1]


@pytest.mark.parametrize("skip_value", ["0", "true", "", None])
def test_ensure_root_venv_non_one_skip_falls_through_to_sync(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, skip_value: str | None
) -> None:
    venv = tmp_path / ".venv"
    scripts = venv / ("Scripts" if sys.platform == "win32" else "bin")
    scripts.mkdir(parents=True)
    _runner._zizmor_bin_in_venv(venv).write_text("", encoding="utf-8")
    monkeypatch.setattr(_runner, "_root_venv_dir", lambda: venv)
    if skip_value is None:
        monkeypatch.delenv("SKIP_VENV_INSTALL", raising=False)
    else:
        monkeypatch.setenv("SKIP_VENV_INSTALL", skip_value)
    monkeypatch.setattr(_runner, "ensure_uv", lambda _root: "uv")
    seen: dict[str, object] = {}

    class _Ok:
        returncode = 0
        stderr = ""
        stdout = ""

    def _run(cmd, **kwargs):  # noqa: ANN001
        seen["cmd"] = list(cmd)
        assert "--check" not in cmd
        return _Ok()

    monkeypatch.setattr(_runner.subprocess, "run", _run)
    assert _runner._ensure_root_venv() == venv
    assert seen["cmd"][:4] == ["uv", "sync", "--locked", "--group"]


def test_ensure_root_venv_skip_install_fails_when_out_of_sync(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    venv = tmp_path / ".venv"
    scripts = venv / ("Scripts" if sys.platform == "win32" else "bin")
    scripts.mkdir(parents=True)
    _runner._zizmor_bin_in_venv(venv).write_text("", encoding="utf-8")
    monkeypatch.setattr(_runner, "_root_venv_dir", lambda: venv)
    monkeypatch.setenv("SKIP_VENV_INSTALL", "1")
    monkeypatch.setattr(_runner, "ensure_uv", lambda _root: "uv")

    class _Drift:
        returncode = 1
        stderr = "Would update zizmor"
        stdout = ""

    monkeypatch.setattr(_runner.subprocess, "run", lambda *a, **k: _Drift())
    with pytest.raises(RuntimeError, match="out of sync"):
        _runner._ensure_root_venv()


def test_ensure_root_venv_sync_failure_and_missing_cli_after_sync(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    venv = tmp_path / ".venv"
    monkeypatch.setattr(_runner, "_root_venv_dir", lambda: venv)
    monkeypatch.delenv("SKIP_VENV_INSTALL", raising=False)
    monkeypatch.setattr(_runner, "ensure_uv", lambda _root: "uv")

    class _Failed:
        returncode = 7
        stderr = ("x" * 600) + "network down at end"
        stdout = ""

    monkeypatch.setattr(_runner.subprocess, "run", lambda *a, **k: _Failed())
    with pytest.raises(RuntimeError, match="exit 7") as exc_info:
        _runner._ensure_root_venv()
    # Prefer the trailing actionable uv error (detail[-500:]), not the head.
    assert "network down at end" in str(exc_info.value)
    assert str(exc_info.value).count("x") <= 500

    class _Ok:
        returncode = 0
        stderr = ""
        stdout = ""

    monkeypatch.setattr(_runner.subprocess, "run", lambda *a, **k: _Ok())
    with pytest.raises(RuntimeError, match="missing after uv sync"):
        _runner._ensure_root_venv()


def test_ensure_root_venv_sync_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    venv = tmp_path / ".venv"
    monkeypatch.setattr(_runner, "_root_venv_dir", lambda: venv)
    monkeypatch.delenv("SKIP_VENV_INSTALL", raising=False)
    monkeypatch.setattr(_runner, "ensure_uv", lambda _root: "uv")

    def _timeout(*_a, **_k):  # noqa: ANN001
        raise subprocess.TimeoutExpired(cmd="uv", timeout=1)

    monkeypatch.setattr(_runner.subprocess, "run", _timeout)
    with pytest.raises(RuntimeError, match="timed out"):
        _runner._ensure_root_venv()


def test_ensure_root_venv_sync_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    venv = tmp_path / ".venv"
    scripts = venv / ("Scripts" if sys.platform == "win32" else "bin")
    scripts.mkdir(parents=True)
    _runner._zizmor_bin_in_venv(venv).write_text("", encoding="utf-8")
    monkeypatch.setattr(_runner, "_root_venv_dir", lambda: venv)
    monkeypatch.delenv("SKIP_VENV_INSTALL", raising=False)
    monkeypatch.setenv("UV_FROZEN", "1")
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_NO_SYNC", "1")
    monkeypatch.setattr(_runner, "ensure_uv", lambda _root: "uv")

    seen: dict[str, object] = {}

    class _Ok:
        returncode = 0
        stderr = ""
        stdout = ""

    def _run(cmd, **kwargs):  # noqa: ANN001
        seen["cmd"] = list(cmd)
        seen["cwd"] = kwargs.get("cwd")
        seen["env"] = kwargs.get("env")
        seen["timeout"] = kwargs.get("timeout")
        return _Ok()

    monkeypatch.setattr(_runner.subprocess, "run", _run)
    assert _runner._ensure_root_venv() == venv
    assert seen["cmd"][:4] == ["uv", "sync", "--locked", "--group"]
    assert seen["cmd"][4] == _runner._ROOT_UV_DEV_GROUP
    assert "--python" in seen["cmd"]
    assert seen["cmd"][seen["cmd"].index("--python") + 1] == sys.executable
    assert seen["cwd"] == str(_runner.ROOT)
    env = seen["env"]
    assert isinstance(env, dict)
    assert env["UV_PROJECT_ENVIRONMENT"] == str(venv.resolve())
    assert "UV_FROZEN" not in env
    assert "UV_OFFLINE" not in env
    assert "UV_NO_SYNC" not in env
    assert seen["timeout"] == _runner.ROOT_VENV_SYNC_TIMEOUT


def test_ensure_root_venv_ignores_path_zizmor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Host PATH zizmor must never satisfy SKIP_VENV_INSTALL or provision."""
    venv = tmp_path / ".venv"
    fake_path = tmp_path / "path-bin"
    fake_path.mkdir()
    path_zizmor = fake_path / ("zizmor.exe" if sys.platform == "win32" else "zizmor")
    path_zizmor.write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", str(fake_path) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(_runner, "_root_venv_dir", lambda: venv)
    monkeypatch.setenv("SKIP_VENV_INSTALL", "1")
    monkeypatch.setattr(
        shutil, "which", lambda name: str(path_zizmor) if name == "zizmor" else None
    )
    with pytest.raises(RuntimeError, match="missing required CLI"):
        _runner._ensure_root_venv()


def test_check_zizmor_fails_when_root_venv_ensure_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _boom() -> Path:
        raise RuntimeError("uv sync failed for root .venv")

    monkeypatch.setattr(_runner, "_ensure_root_venv", _boom)
    result = _runner._check_zizmor(tmp_path)
    assert result.status == "FAIL"
    assert "uv sync failed" in result.detail


def test_check_zizmor_fails_on_oserror_running_binary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    venv = tmp_path / ".venv"
    monkeypatch.setattr(_runner, "_ensure_root_venv", lambda: venv)
    monkeypatch.setattr(_runner, "_zizmor_bin_in_venv", lambda _v: tmp_path / "missing-zizmor")

    def _boom(*_a, **_k):  # noqa: ANN001
        raise OSError("WinError 2 file not found")

    monkeypatch.setattr(_runner.subprocess, "run", _boom)
    result = _runner._check_zizmor(tmp_path)
    assert result.status == "FAIL"
    assert "file not found" in result.detail.lower() or "WinError" in result.detail


def test_check_zizmor_fails_on_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    venv = tmp_path / ".venv"
    monkeypatch.setattr(_runner, "_ensure_root_venv", lambda: venv)
    monkeypatch.setattr(_runner, "_zizmor_bin_in_venv", lambda _v: tmp_path / "zizmor")

    def _timeout(*_a, **_k):  # noqa: ANN001
        raise subprocess.TimeoutExpired(cmd="zizmor", timeout=1)

    monkeypatch.setattr(_runner.subprocess, "run", _timeout)
    result = _runner._check_zizmor(tmp_path)
    assert result.status == "FAIL"
    assert "timed out" in result.detail


def test_check_zizmor_runs_venv_binary_and_writes_artifact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    venv = tmp_path / ".venv"
    scripts = venv / ("Scripts" if sys.platform == "win32" else "bin")
    scripts.mkdir(parents=True)
    fake_bin = _runner._zizmor_bin_in_venv(venv)
    fake_bin.write_text("", encoding="utf-8")
    monkeypatch.setattr(_runner, "_ensure_root_venv", lambda: venv)

    class _Proc:
        returncode = 0
        stdout = '[{"determinations":{"severity":"Medium"}}]'
        stderr = "note: offline"

    def _run(cmd, **kwargs):  # noqa: ANN001
        assert cmd[0] == str(fake_bin)
        assert "--format" in cmd and "json" in cmd
        assert "--offline" in cmd
        assert "--no-progress" in cmd
        assert str(_runner.ROOT / ".github" / "workflows") in cmd
        assert kwargs.get("cwd") == str(_runner.ROOT)
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("timeout") == _runner.ZIZMOR_TIMEOUT
        return _Proc()

    monkeypatch.setattr(_runner.subprocess, "run", _run)
    result = _runner._check_zizmor(tmp_path)
    assert result.status == "PASS"
    assert (tmp_path / "zizmor.json").read_text(encoding="utf-8") == _Proc.stdout
    assert (tmp_path / "zizmor.stderr.txt").read_text(encoding="utf-8") == "note: offline"


def test_check_zizmor_empty_stdout_tool_error_is_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    venv = tmp_path / ".venv"
    monkeypatch.setattr(_runner, "_ensure_root_venv", lambda: venv)
    monkeypatch.setattr(_runner, "_zizmor_bin_in_venv", lambda _v: tmp_path / "zizmor")

    class _Proc:
        returncode = 2
        stdout = ""
        stderr = "internal panic"

    monkeypatch.setattr(_runner.subprocess, "run", lambda *a, **k: _Proc())
    result = _runner._check_zizmor(tmp_path)
    assert result.status == "FAIL"
    assert (tmp_path / "zizmor.json").read_text(encoding="utf-8") == ""
    assert "internal panic" in result.detail


def test_check_zizmor_surfaces_high_findings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    venv = tmp_path / ".venv"
    monkeypatch.setattr(_runner, "_ensure_root_venv", lambda: venv)
    monkeypatch.setattr(_runner, "_zizmor_bin_in_venv", lambda _v: tmp_path / "zizmor")

    class _Proc:
        returncode = 13
        stdout = '[{"determinations":{"severity":"High"}}]'
        stderr = ""

    monkeypatch.setattr(_runner.subprocess, "run", lambda *a, **k: _Proc())
    result = _runner._check_zizmor(tmp_path)
    assert result.status == "FAIL"
    assert "high/critical" in result.detail


def test_run_gha_checks_zizmor_fail_and_skip_propagation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir = tmp_path / "test-results"
    monkeypatch.setattr(_runner, "ROOT", tmp_path)

    def _pass(name: str) -> _runner.StepResult:
        return _runner.StepResult(name, "PASS", "ok")

    monkeypatch.setattr(
        _runner, "_check_optional_import_typing", lambda: _pass("Optional Import Typing Guard")
    )
    monkeypatch.setattr(_runner, "_check_actionlint", lambda _d: _pass("GHA Actionlint"))
    monkeypatch.setattr(_runner, "_check_action_versions", lambda: _pass("GHA Version Guard"))
    monkeypatch.setattr(
        _runner,
        "_check_zizmor",
        lambda _d: _runner.StepResult("GHA Zizmor (Security)", "FAIL", "high"),
    )
    monkeypatch.setattr(_runner, "_print_step_result", lambda _r: None)
    failed = _runner._run_gha_checks()
    zizmor_fail = next(s for s in failed if s.name == "GHA Zizmor (Security)")
    assert zizmor_fail.ok is False
    assert zizmor_fail.skipped is False

    monkeypatch.setattr(
        _runner,
        "_check_zizmor",
        lambda _d: _runner.StepResult("GHA Zizmor (Security)", "SKIP", "n/a"),
    )
    skipped = _runner._run_gha_checks()
    zizmor_skip = next(s for s in skipped if s.name == "GHA Zizmor (Security)")
    assert zizmor_skip.ok is False
    assert zizmor_skip.skipped is True
    assert results_dir.is_dir() or (tmp_path / "test-results").is_dir()


def test_check_python_locks_script_includes_repo_root() -> None:
    script = (_runner.REPO_ROOT / "scripts" / "check_python_locks.py").read_text(encoding="utf-8")
    assert re.search(r"for cwd in\s*\(\s*root\s*,", script), (
        "check_python_locks.py must uv lock --check the repo root first"
    )
    assert "OPC_UA_Clients" in script


def test_check_python_locks_main_checks_root_first_and_propagates_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts_dir = _runner.REPO_ROOT / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import check_python_locks as locks

    calls: list[Path] = []

    def _run(cmd, **kwargs):  # noqa: ANN001
        calls.append(Path(kwargs["cwd"]))

        class _Proc:
            returncode = 1 if len(calls) == 1 else 0

        return _Proc()

    monkeypatch.setattr(locks, "ensure_uv", lambda _root: "uv")
    monkeypatch.setattr(locks.subprocess, "run", _run)
    assert locks.main() == 1
    assert calls[0] == _runner.REPO_ROOT
    assert len(calls) == 5


def test_python_locks_and_workflow_guard_trigger_on_root_pyproject() -> None:
    """Root zizmor pin / lock / Renovate edits must fire lock + lockstep guards locally."""
    import yaml

    config = yaml.safe_load(
        (_runner.REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    local_hooks = next(repo for repo in config["repos"] if repo["repo"] == "local")["hooks"]
    locks = next(hook for hook in local_hooks if hook["id"] == "python-locks-current")
    assert locks["name"] == "Python locks up to date"
    assert "^pyproject\\.toml$" in locks["files"]
    assert "^uv\\.lock$" in locks["files"]
    assert re.search(locks["files"], "pyproject.toml")
    assert re.search(locks["files"], "uv.lock")
    guard = next(hook for hook in local_hooks if hook["id"] == "workflow-policy-guard")
    assert "^pyproject\\.toml$" in guard["files"]
    assert "^renovate\\.json$" in guard["files"]
    assert "^tests/test_renovate_policy\\.py$" in guard["files"]
    assert "tests/test_renovate_policy.py" in guard["args"]


def test_development_md_root_locked_cli_heading_matches_runner_pointer() -> None:
    """Runner comment must keep pointing at a real DEVELOPMENT.md heading."""
    runner = (_runner.REPO_ROOT / "run_all_tests.py").read_text(encoding="utf-8")
    docs = (_runner.REPO_ROOT / "docs" / "DEVELOPMENT.md").read_text(encoding="utf-8")
    assert 'docs/DEVELOPMENT.md ("Adding a root-locked CLI")' in runner
    assert re.search(r"^#### Adding a root-locked CLI\s*$", docs, re.MULTILINE)


def test_connection_manager_session_id_uses_web_crypto_only() -> None:
    root = Path(__file__).resolve().parents[1]
    connection_manager_path = (
        root
        / "OPC_UA_Clients"
        / "Release2"
        / "IJT_Web_Client"
        / "src"
        / "javascripts"
        / "ijt-support"
        / "connection"
        / "connection-manager.mjs"
    )
    connection_manager = connection_manager_path.read_text(encoding="utf-8")
    create_session_id = connection_manager.split("function createSessionId ()", 1)[1].split(
        "export class ConnectionManager",
        1,
    )[0]
    eslint_config = (root / "OPC_UA_Clients/Release2/IJT_Web_Client/eslint.config.mjs").read_text(
        encoding="utf-8"
    )

    assert "globalThis.crypto.randomUUID()" in create_session_id
    assert "Math.random" not in create_session_id
    assert "Date.now" not in create_session_id
    assert "src/javascripts/ijt-support/connection/connection-manager.mjs" in eslint_config
    assert "src/javascripts/ijt-support/connection/auth/**/*.mjs" in eslint_config
    assert "src/javascripts/ijt-support/connection/token/**/*.mjs" in eslint_config
    assert "src/javascripts/ijt-support/connection/nonce/**/*.mjs" in eslint_config
    assert 'callee.object.name="Math"' in eslint_config
    assert 'callee.property.name="random"' in eslint_config


def test_wait_for_port_missing_ok_logs_non_error(caplog) -> None:
    with caplog.at_level(logging.INFO, logger="run_all_tests"):
        ready = _runner._wait_for_port(65000, timeout=0, missing_ok=True)

    assert ready is False
    assert "No existing OPC UA server detected" in caplog.text
    assert "Server did not become ready" not in caplog.text


def test_server_linux_package_smoke_is_default_phase2_suite() -> None:
    phase2_specs = _runner.phase2_specs()
    assert "server-linux-package-smoke" in phase2_specs
    assert (
        phase2_specs["server-linux-package-smoke"].runner
        is _runner._suite_server_linux_package_smoke
    )


def test_opcua_security_suites_are_opt_in_phase2_suites() -> None:
    opcua_security_suite_ids = {
        "csharp-client-opcua-security-windows",
        "csharp-client-opcua-security-linux",
        "console-client-opcua-security-windows",
        "console-client-opcua-security-linux",
    }

    assert opcua_security_suite_ids.isdisjoint(_runner.phase2_specs())
    assert opcua_security_suite_ids <= set(_runner.phase2_specs(include_opcua_security=True))


def test_opcua_security_suites_delegate_to_sub_runners(monkeypatch) -> None:
    calls: list[dict] = []

    def _fake_delegate_to_runner(**kwargs):
        calls.append(kwargs)
        return _runner.SuiteResult(kwargs["name"], True, 0.0)

    monkeypatch.setattr(_runner, "_delegate_to_runner", _fake_delegate_to_runner)

    results = [
        _runner._suite_csharp_opcua_security_windows(),
        _runner._suite_csharp_opcua_security_linux(),
        _runner._suite_console_opcua_security_windows(),
        _runner._suite_console_opcua_security_linux(),
    ]

    assert all(result.ok for result in results)
    assert [call["name"] for call in calls] == [
        "csharp-client-opcua-security-windows",
        "csharp-client-opcua-security-linux",
        "console-client-opcua-security-windows",
        "console-client-opcua-security-linux",
    ]
    assert [call["phase_args"][:5] for call in calls] == [
        [
            "--opcua-security",
            "--opcua-security-target",
            "csharp-client-opcua-security-windows",
            "--opcua-security-sut",
            "windows",
        ],
        [
            "--opcua-security",
            "--opcua-security-target",
            "csharp-client-opcua-security-linux",
            "--opcua-security-sut",
            "linux",
        ],
        [
            "--opcua-security",
            "--opcua-security-target",
            "console-client-opcua-security-windows",
            "--opcua-security-sut",
            "windows",
        ],
        [
            "--opcua-security",
            "--opcua-security-target",
            "console-client-opcua-security-linux",
            "--opcua-security-sut",
            "linux",
        ],
    ]
    assert calls[0]["extra_env"]["OPCUA_SERVER_PORT"] == str(
        _runner.OPCUA_SERVER_PORT_CSHARP_OPCUA_SECURITY_WINDOWS
    )
    assert calls[0]["extra_env"]["IJT_SERVER_URL"].endswith(":40475")
    assert calls[1]["extra_env"]["IJT_DOCKER_COMPOSE_BUILD"] == "0"
    assert calls[2]["extra_env"]["OPCUA_SERVER_URL"].endswith(":40477")
    assert calls[3]["extra_env"]["IJT_DOCKER_COMPOSE_BUILD"] == "0"
    assert all("--junit-xml" not in call["phase_args"] for call in calls[2:])
    assert all(call["timeout"] == 1200 for call in calls)


def test_csharp_client_and_generated_types_share_default_opc_foundation_version() -> None:
    client_project = (
        _runner.REPO_ROOT
        / "OPC_UA_Clients"
        / "Release2"
        / "IJT_CSharp_Client"
        / "IJT_CSharp_Client.csproj"
    )
    central_packages = (
        _runner.REPO_ROOT
        / "OPC_UA_Clients"
        / "Release2"
        / "IJT_CSharp_Client"
        / "Directory.Packages.props"
    )
    types_props = (
        _runner.REPO_ROOT
        / "OPC_UA_Clients"
        / "Release2"
        / "IJT_CSharp_Client"
        / "Types"
        / "Directory.Build.props"
    )

    client_root = ET.parse(client_project).getroot()
    central_packages_root = ET.parse(central_packages).getroot()
    types_root = ET.parse(types_props).getroot()
    assert (
        next(
            ref.attrib.get("Version")
            for ref in client_root.iter("PackageReference")
            if ref.attrib.get("Include") == "OPCFoundation.NetStandard.Opc.Ua"
        )
        is None
    )
    central_opc_version = next(
        prop.text for prop in central_packages_root.iter("OpcFoundationVersion")
    )
    central_client_version = next(
        version.attrib["Version"]
        for version in central_packages_root.iter("PackageVersion")
        if version.attrib.get("Include") == "OPCFoundation.NetStandard.Opc.Ua"
    )
    central_core_version = next(
        version.attrib["Version"]
        for version in central_packages_root.iter("PackageVersion")
        if version.attrib.get("Include") == "OPCFoundation.NetStandard.Opc.Ua.Core"
    )
    client_only_types_version = next(
        prop.text
        for prop in types_root.iter("OpcFoundationVersion")
        if prop.attrib.get("Condition") == "'$(OpcUaClientOnly)' == 'true'"
    )

    assert central_client_version == "$(OpcFoundationVersion)"
    assert central_core_version == "$(OpcFoundationVersion)"
    assert central_opc_version != client_only_types_version


def test_csharp_lockfiles_track_generated_type_opc_foundation_ranges() -> None:
    csharp_root = _runner.REPO_ROOT / "OPC_UA_Clients" / "Release2" / "IJT_CSharp_Client"
    central_packages = csharp_root / "Directory.Packages.props"
    default_opc_foundation_version = next(
        prop.text for prop in ET.parse(central_packages).getroot().iter("OpcFoundationVersion")
    )
    expected_range = f"[{default_opc_foundation_version}, )"
    generated_type_projects = {
        "uamodel.amb",
        "uamodel.di",
        "uamodel.ia",
        "uamodel.ijtbase",
        "uamodel.ijttightening",
        "uamodel.machinery",
        "uamodel.machineryresult",
    }
    lock_paths = [
        csharp_root / "packages.lock.json",
        csharp_root / "Tests" / "IJT_CSharp_Client.Tests" / "packages.lock.json",
    ]

    for lock_path in lock_paths:
        lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
        dependencies = lock_data["dependencies"]["net10.0"]
        for project_name in generated_type_projects:
            core_range = dependencies[project_name]["dependencies"][
                "OPCFoundation.NetStandard.Opc.Ua.Core"
            ]
            assert core_range == expected_range, f"{lock_path}: {project_name}"


def test_csharp_security_x509_user_role_is_merged_after_tryadd() -> None:
    fixture = (
        _runner.REPO_ROOT
        / "OPC_UA_Clients"
        / "Release2"
        / "IJT_CSharp_Client"
        / "Tests"
        / "IJT_CSharp_Client.Tests"
        / "OpcUaServerFixture.cs"
    ).read_text(encoding="utf-8")

    assert 'EnsureUserHasRole(configuredUsers["user1"], "SecurityAdmin");' in fixture
    assert 'configuredUsers["user1"]["x509ThumbprintSha1Hex"]' in fixture
    assert 'TryAdd("user1", User("user1", "password", ["SecurityAdmin"]' not in fixture


def test_phase1_js_suites_forward_nested_vitest_worker_budget(monkeypatch) -> None:
    calls: list[dict] = []

    def _fake_delegate_to_runner(**kwargs):
        calls.append(kwargs)
        return _runner.SuiteResult(kwargs["name"], True, 0.0)

    monkeypatch.delenv("IJT_VITEST_MAX_WORKERS", raising=False)
    monkeypatch.setattr(_runner, "_delegate_to_runner", _fake_delegate_to_runner)

    assert _runner._suite_webclient_js_unit().ok
    assert _runner._suite_node_unit().ok
    assert len(calls) == 2
    expected = str(_runner._default_vitest_max_workers())
    assert calls[0]["extra_env"]["IJT_VITEST_MAX_WORKERS"] == expected
    assert calls[1]["extra_env"]["IJT_VITEST_MAX_WORKERS"] == expected

    calls.clear()
    monkeypatch.setenv("IJT_VITEST_MAX_WORKERS", "3")
    assert _runner._suite_webclient_js_unit().ok
    assert calls[0]["extra_env"]["IJT_VITEST_MAX_WORKERS"] == "3"


def test_webclient_live_suites_are_split_by_test_type(monkeypatch) -> None:
    calls: list[dict] = []

    def _fake_delegate_to_runner(**kwargs):
        calls.append(kwargs)
        return _runner.SuiteResult(kwargs["name"], True, 0.0)

    monkeypatch.setattr(_runner, "_delegate_to_runner", _fake_delegate_to_runner)
    monkeypatch.setattr(_runner, "_find_cmd", lambda names: "docker")
    monkeypatch.setattr(_runner, "_docker_daemon_running", lambda docker: True)
    monkeypatch.setattr(_runner, "_docker_linux_engine_skip_note", lambda docker: None)

    results = [
        _runner._suite_webclient_live_python_opcua(),
        _runner._suite_webclient_live_python_backend(),
        _runner._suite_webclient_live_python_lifecycle(),
        _runner._suite_webclient_live_e2e_smoke(),
        _runner._suite_webclient_live_e2e_features(),
        _runner._suite_webclient_live_e2e_regression(),
        _runner._suite_webclient_docker_unit(),
        _runner._suite_webclient_docker_smoke(),
    ]

    assert all(result.ok for result in results)
    expected_suites = {
        "web-client-live-opcua-direct",
        "web-client-live-websocket-api",
        "web-client-live-websocket-connection",
        "web-client-e2e-smoke",
        "web-client-e2e-features",
        "web-client-e2e-regression",
        "web-client-docker-unit",
        "web-client-docker-smoke",
    }
    assert expected_suites <= set(_runner.phase2_specs())
    assert "webclient-live" not in _runner.SUITE_REGISTRY
    assert [call["phase_args"] for call in calls] == [
        ["--python-opcua-only"],
        ["--python-backend-only"],
        ["--python-lifecycle-only"],
        ["--playwright-smoke-only"],
        ["--playwright-features-only"],
        ["--playwright-regression-only"],
        ["--docker-unit-only"],
        ["--docker-smoke-only"],
    ]
    assert calls[0]["extra_env"]["OPCUA_SERVER_PORT"] == str(_runner.OPCUA_SERVER_PORT_WEB_CLIENT)
    assert calls[0]["extra_env"]["IJT_WEB_TEST_RESULTS_DIR"] == str(
        _runner.WEB_CLIENT_RESULTS_DIR / "python-opcua"
    )
    assert (
        calls[1]["extra_env"]["WS_TEST_URL"]
        == f"ws://localhost:{_runner.WEB_CLIENT_WS_PORT_BACKEND}"
    )
    assert calls[3]["extra_env"]["IJT_WEB_TEST_RESULTS_DIR"] == str(
        _runner.WEB_CLIENT_RESULTS_DIR / "e2e-smoke"
    )
    assert calls[4]["extra_env"]["UI_TEST_PORT"] == str(_runner.WEB_CLIENT_UI_PORT_E2E_FEATURES)
    assert calls[4]["extra_env"]["IJT_WEB_TEST_RESULTS_DIR"] == str(
        _runner.WEB_CLIENT_RESULTS_DIR / "e2e-features"
    )
    assert calls[4]["extra_env"]["IJT_PLAYWRIGHT_FEATURE_WORKERS"] == str(
        _runner.WEB_CLIENT_E2E_FEATURE_WORKERS
    )
    assert calls[4]["timeout"] == _runner.WEB_CLIENT_E2E_FEATURES_TIMEOUT
    assert calls[5]["timeout"] == _runner.WEB_CLIENT_E2E_REGRESSION_TIMEOUT
    assert calls[6]["extra_env"]["IJT_WEB_TEST_RESULTS_DIR"] == str(
        _runner.WEB_CLIENT_RESULTS_DIR / "docker-unit"
    )
    assert calls[6]["timeout"] == _runner.DOCKER_BUILD_TIMEOUT + 1200
    assert calls[7]["extra_env"]["IJT_WEB_TEST_RESULTS_DIR"] == str(
        _runner.WEB_CLIENT_RESULTS_DIR / "docker-smoke"
    )
    assert calls[7]["extra_env"]["WEB_CLIENT_HTTP_PORT"] == str(
        _runner.WEB_CLIENT_UI_PORT_DOCKER_SMOKE
    )
    assert calls[7]["extra_env"]["WEB_CLIENT_WS_PORT"] == str(
        _runner.WEB_CLIENT_WS_PORT_DOCKER_SMOKE
    )
    assert calls[7]["timeout"] == _runner.DOCKER_BUILD_TIMEOUT + 180


def test_webclient_compatibility_smoke_is_opt_in_suite(monkeypatch) -> None:
    calls: list[dict] = []

    def _fake_delegate_to_runner(**kwargs):
        calls.append(kwargs)
        return _runner.SuiteResult(kwargs["name"], True, 0.0)

    monkeypatch.setattr(_runner.platform, "system", lambda: "Windows")
    monkeypatch.setattr(_runner, "_edge_executable_available", lambda: True)
    monkeypatch.setattr(_runner, "_delegate_to_runner", _fake_delegate_to_runner)

    spec = _runner.SUITE_REGISTRY["web-client-compatibility-smoke"]
    result = _runner._suite_webclient_compatibility_smoke()

    assert _runner.SuiteGroup.PHASE2_WEB_COMPATIBILITY.value == "phase2-web-compatibility"
    assert spec.display_name == "Web Client - Edge Compatibility Smoke"
    assert spec.group is _runner.SuiteGroup.PHASE2_WEB_COMPATIBILITY
    assert spec.runner is _runner._suite_webclient_compatibility_smoke
    assert "web-client-compatibility-smoke" not in _runner.phase1_specs()
    assert "web-client-compatibility-smoke" not in _runner.phase2_specs()
    assert result.ok
    assert calls == [
        {
            "name": "web-client-compatibility-smoke",
            "runner_dir": _runner.WEB_CLIENT_DIR,
            "phase_args": ["--compatibility-smoke-only"],
            "label": "webclient runner (compatibility-smoke)",
            "extra_env": {
                "IJT_WEB_TEST_RESULTS_DIR": str(
                    _runner.WEB_CLIENT_RESULTS_DIR / "compatibility-smoke"
                )
            },
        }
    ]


def test_webclient_compatibility_smoke_skips_when_not_windows(monkeypatch) -> None:
    def fail_if_edge_checked():
        raise AssertionError("non-Windows skip should not inspect Edge")

    monkeypatch.setattr(_runner.platform, "system", lambda: "Linux")
    monkeypatch.setattr(_runner, "_edge_executable_available", fail_if_edge_checked)

    result = _runner._suite_webclient_compatibility_smoke()

    assert result.ok
    assert result.skipped
    assert result.notes == ["Windows-only suite"]


def test_webclient_compatibility_smoke_skips_without_edge(monkeypatch) -> None:
    def fail_if_delegated(**_kwargs):
        raise AssertionError("compatibility smoke should skip before delegating")

    monkeypatch.setattr(_runner.platform, "system", lambda: "Windows")
    monkeypatch.setattr(_runner, "_edge_executable_available", lambda: False)
    monkeypatch.setattr(_runner, "_delegate_to_runner", fail_if_delegated)

    result = _runner._suite_webclient_compatibility_smoke()

    assert result.ok
    assert result.skipped
    assert result.notes == ["Microsoft Edge not installed"]


def test_delegate_to_runner_reports_child_failure(monkeypatch, capsys) -> None:
    def _fake_run_captured(*_args, **_kwargs):
        return 1, "child runner failed\n"

    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="web-client-e2e-features",
        runner_dir=Path(__file__).resolve().parents[1],
        phase_args=["--playwright-features-only"],
        label="webclient runner (e2e-features)",
    )
    rc = _runner._print_summary([result], total_time=1.0)

    output = capsys.readouterr().out
    assert result.ok is False
    assert result.skipped is False
    assert rc == 1
    assert "Web Client - Browser Feature Coverage" in output
    assert "FAIL" in output
    assert "ONE OR MORE SUITES FAILED" in output


def test_delegate_to_runner_propagates_child_skip(monkeypatch) -> None:
    child_output = "Result: PASS   Checks: 0 passed, 0 failed, 1 skipped\n"

    def _fake_run_captured(*_args, **_kwargs):
        return 0, child_output

    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="csharp-client-static",
        runner_dir=Path(__file__).resolve().parents[1],
        phase_args=["--phase1"],
        label="csharp runner (phase1)",
    )

    assert result.ok is True
    assert result.skipped is True
    assert result.counts == "1 skipped"


def test_print_summary_reports_suite_and_test_totals(capsys) -> None:
    results = [
        _runner.SuiteResult("server-smoke", True, duration=1.0, counts="10 passed"),
        _runner.SuiteResult("web-client-docker-smoke", True, duration=2.0),
        _runner.SuiteResult(
            "csharp-client-opcua-security-windows",
            True,
            duration=2.5,
            counts="9 passed",
        ),
        _runner.SuiteResult(
            "test-client-live-specification-tests",
            True,
            duration=3.0,
            counts="713 passed, 140 skipped",
        ),
    ]

    rc = _runner._print_summary(results, total_time=6.0)

    output = capsys.readouterr().out
    assert rc == 0
    assert "Server - Native Smoke" in output
    assert "10 passed" in output
    assert "Web Client - Docker Image Smoke" in output
    assert "C# OPC UA Security - Windows" in output
    assert "Not reported" in output
    assert "4 total suites; 4 passed, 0 failed, 0 skipped" in output
    assert "872 total tests; 732 passed, 0 failed, 0 errors, 140 skipped" in output
    assert "TOTAL TIME (Parallel)" in output
    assert "Slowest suites:" in output


def test_server_linux_package_smoke_skips_without_docker(monkeypatch) -> None:
    monkeypatch.setattr(_runner, "_find_cmd", lambda names: None)

    result = _runner._suite_server_linux_package_smoke()

    assert result.ok
    assert result.skipped
    assert result.notes == ["docker not in PATH"]


def test_webclient_docker_smoke_skips_without_docker(monkeypatch) -> None:
    monkeypatch.setattr(_runner, "_find_cmd", lambda names: None)

    result = _runner._suite_webclient_docker_smoke()

    assert result.ok
    assert result.skipped
    assert result.notes == ["docker not in PATH"]


def test_webclient_docker_smoke_skips_when_docker_daemon_is_not_running(monkeypatch) -> None:
    def fail_if_delegated(**_kwargs):
        raise AssertionError("webclient docker smoke should skip before delegating")

    monkeypatch.setattr(_runner, "_find_cmd", lambda names: "docker")
    monkeypatch.setattr(_runner, "_docker_daemon_running", lambda docker: False)
    monkeypatch.setattr(_runner, "_delegate_to_runner", fail_if_delegated)

    result = _runner._suite_webclient_docker_smoke()

    assert result.ok
    assert result.skipped
    assert result.notes == ["Docker daemon not running"]


def test_server_linux_package_smoke_fails_when_package_missing(monkeypatch) -> None:
    monkeypatch.setattr(_runner, "_find_cmd", lambda names: "docker")
    monkeypatch.setattr(_runner, "_docker_daemon_running", lambda docker: True)
    monkeypatch.setattr(_runner, "_docker_linux_engine_skip_note", lambda docker: None)
    monkeypatch.setattr(_runner, "_LINUX_PACKAGE_ZIP", Path("missing.zip"))

    result = _runner._suite_server_linux_package_smoke()

    assert not result.ok
    assert not result.skipped
    assert result.notes == ["missing package: missing.zip"]


def test_server_linux_package_smoke_skips_on_windows_docker_engine(monkeypatch) -> None:
    monkeypatch.setattr(_runner, "_find_cmd", lambda names: "docker")
    monkeypatch.setattr(_runner, "_docker_daemon_running", lambda docker: True)
    monkeypatch.setattr(
        _runner,
        "_docker_linux_engine_skip_note",
        lambda docker: (
            "Docker is running Windows containers; switch Docker Desktop to Linux containers"
        ),
    )

    result = _runner._suite_server_linux_package_smoke()

    assert result.ok
    assert result.skipped
    assert "Windows containers" in result.notes[0]


def test_docker_linux_engine_skip_note_classifies_engine_modes(monkeypatch) -> None:
    monkeypatch.setattr(_runner, "_docker_engine_ostype", lambda docker: "linux")
    assert _runner._docker_linux_engine_skip_note("docker") is None

    monkeypatch.setattr(_runner, "_docker_engine_ostype", lambda docker: "windows")
    assert "Windows containers" in _runner._docker_linux_engine_skip_note("docker")

    monkeypatch.setattr(_runner, "_docker_engine_ostype", lambda docker: None)
    assert (
        _runner._docker_linux_engine_skip_note("docker")
        == "Docker daemon OSType could not be determined"
    )


def test_docker_suites_share_cli_lock_path() -> None:
    """Parallel Phase 2 Docker suites must serialize on one lock file."""
    root_source = (_runner.REPO_ROOT / "run_all_tests.py").read_text(encoding="utf-8")
    web_source = (_runner.WEB_CLIENT_DIR / "run_all_tests.py").read_text(encoding="utf-8")

    assert '_DOCKER_CLI_LOCK = REPO_ROOT / "tmp" / "docker-cli.lock"' in root_source
    assert "_docker_cli_exclusive" in root_source
    assert "with _docker_cli_exclusive()" in root_source
    assert '_REPO_ROOT / "tmp" / "docker-cli.lock"' in web_source
    assert "preparation_lock" in web_source


def test_server_linux_package_smoke_uses_dedicated_docker_port(monkeypatch) -> None:
    class _ExistingPath:
        def __init__(self, name: str) -> None:
            self.name = name

        def exists(self) -> bool:
            return True

        def __str__(self) -> str:
            return self.name

    package = _ExistingPath("OPC_UA_IJT_Server_Simulator_Linux.zip")
    smoke_test = _ExistingPath("smoke_test.py")
    commands: list[list[str]] = []
    timeouts: dict[str, int] = {}
    waited_ports: list[int] = []

    class _Completed:
        returncode = 0

    def _fake_subprocess_run(*args, **kwargs):
        return _Completed()

    def _fake_run_captured(cmd, **kwargs):
        commands.append(cmd)
        label = kwargs.get("label")
        if label:
            timeouts[label] = kwargs.get("timeout", _runner.SUITE_TIMEOUT)
        return 0, "ok"

    def _fake_wait_for_port(port, timeout=90, missing_ok=False):
        waited_ports.append(port)
        return True

    monkeypatch.setattr(_runner, "_find_cmd", lambda names: "docker")
    monkeypatch.setattr(_runner, "_docker_daemon_running", lambda docker: True)
    monkeypatch.setattr(_runner, "_docker_linux_engine_skip_note", lambda docker: None)
    monkeypatch.setattr(_runner, "_LINUX_PACKAGE_ZIP", package)
    monkeypatch.setattr(_runner, "SMOKE_TEST", smoke_test)
    monkeypatch.setattr(_runner, "_current_python", lambda: "python")
    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)
    monkeypatch.setattr(_runner, "_wait_for_port", _fake_wait_for_port)
    monkeypatch.setattr(_runner.subprocess, "run", _fake_subprocess_run)

    result = _runner._suite_server_linux_package_smoke()

    assert result.ok
    assert waited_ports == [_runner.OPCUA_SERVER_PORT_SERVER_DOCKER]
    assert timeouts["docker build (Linux package smoke)"] == _runner.DOCKER_BUILD_TIMEOUT
    docker_run = next(cmd for cmd in commands if cmd[:2] == ["docker", "run"])
    assert (
        f"{_runner.OPCUA_SERVER_PORT_SERVER_DOCKER}:{_runner.OPCUA_SERVER_PORT_SERVER_DOCKER}"
    ) in docker_run
    smoke_cmd = next(cmd for cmd in commands if str(smoke_test) in cmd)
    assert f"opc.tcp://localhost:{_runner.OPCUA_SERVER_PORT_SERVER_DOCKER}" in smoke_cmd


def test_webclient_docker_smoke_skips_on_windows_docker_engine(monkeypatch) -> None:
    monkeypatch.setattr(_runner, "_find_cmd", lambda names: "docker")
    monkeypatch.setattr(_runner, "_docker_daemon_running", lambda docker: True)
    monkeypatch.setattr(
        _runner,
        "_docker_linux_engine_skip_note",
        lambda docker: (
            "Docker is running Windows containers; switch Docker Desktop to Linux containers"
        ),
    )

    result = _runner._suite_webclient_docker_smoke()

    assert result.ok
    assert result.skipped
    assert "Windows containers" in result.notes[0]


def test_all_runner_https_preflights_use_requests_rules_endpoint(monkeypatch) -> None:
    seen: list[tuple[str, float]] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

    class _Requests:
        @staticmethod
        def get(url: str, timeout: float):
            seen.append((url, timeout))
            return _Response()

    monkeypatch.setitem(sys.modules, "requests", _Requests)

    for relative_path, module_name in _RUNNER_PATHS:
        module = _load_runner_at(relative_path, module_name)
        assert module._is_https_reachable("semgrep.dev")

    assert seen == [("https://semgrep.dev/c/p/default", 5.0)] * len(_RUNNER_PATHS)


def test_all_runner_https_preflights_use_pypi_json_endpoint(monkeypatch) -> None:
    seen: list[tuple[str, float]] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

    class _Requests:
        @staticmethod
        def get(url: str, timeout: float):
            seen.append((url, timeout))
            return _Response()

    monkeypatch.setitem(sys.modules, "requests", _Requests)

    for relative_path, module_name in _RUNNER_PATHS:
        module = _load_runner_at(relative_path, f"{module_name}_pypi_endpoint")
        assert module._is_https_reachable("pypi.org")

    assert seen == [("https://pypi.org/pypi/pip/json", 5.0)] * len(_RUNNER_PATHS)


def test_all_runner_https_preflights_fail_fast_on_requests_tls_error(monkeypatch) -> None:
    seen: list[str] = []

    class _Requests:
        @staticmethod
        def get(url: str, timeout: float):
            seen.append(url)
            raise RuntimeError("certificate verify failed")

    monkeypatch.setitem(sys.modules, "requests", _Requests)

    for relative_path, module_name in _RUNNER_PATHS:
        module = _load_runner_at(relative_path, f"{module_name}_tls_error")
        assert not module._is_https_reachable("semgrep.dev")

    assert seen == ["https://semgrep.dev/c/p/default"] * len(_RUNNER_PATHS)


def test_node_and_web_npm_install_steps_suppress_funding_and_inline_audit_noise() -> None:
    node = _load_runner_at(
        "OPC_UA_Clients/Release1/IJT_Node_Client/run_all_tests.py",
        "ijt_node_runner_npm_flags",
    )
    web = _load_runner_at(
        "OPC_UA_Clients/Release2/IJT_Web_Client/run_all_tests.py",
        "ijt_web_client_runner_npm_flags",
    )

    for module in (node, web):
        assert "--no-audit" in module._NPM_INSTALL_FLAGS
        assert "--no-fund" in module._NPM_INSTALL_FLAGS


def test_node_and_web_npm_audit_network_policy_is_strict_by_default(monkeypatch) -> None:
    monkeypatch.delenv("IJT_NPM_AUDIT_MODE", raising=False)
    node = _load_runner_at(
        "OPC_UA_Clients/Release1/IJT_Node_Client/run_all_tests.py",
        "ijt_node_runner_npm_audit_strict",
    )
    web = _load_runner_at(
        "OPC_UA_Clients/Release2/IJT_Web_Client/run_all_tests.py",
        "ijt_web_client_runner_npm_audit_strict",
    )

    node_status, node_detail = node._npm_audit_outcome(
        1, "npm error audit endpoint returned an error: 503 Service Unavailable", 0, 0
    )
    web_rc, web_detail = web._npm_audit_outcome(
        1, "npm error audit endpoint returned an error: 503 Service Unavailable"
    )

    assert (node_status, node_detail) == ("FAIL", "registry unavailable (strict mode)")
    assert (web_rc, web_detail) == (1, "npm audit registry unavailable (strict mode)")


def test_node_and_web_npm_audit_offline_mode_only_allows_network_failure(
    monkeypatch,
) -> None:
    monkeypatch.setenv("IJT_NPM_AUDIT_MODE", "offline")
    node = _load_runner_at(
        "OPC_UA_Clients/Release1/IJT_Node_Client/run_all_tests.py",
        "ijt_node_runner_npm_audit_offline",
    )
    web = _load_runner_at(
        "OPC_UA_Clients/Release2/IJT_Web_Client/run_all_tests.py",
        "ijt_web_client_runner_npm_audit_offline",
    )
    network_output = "npm error audit endpoint returned an error: 503 Service Unavailable"
    vulnerability_output = json.dumps({"metadata": {"vulnerabilities": {"critical": 1, "high": 2}}})

    assert node._npm_audit_outcome(1, network_output, 0, 0)[0] == "WARN"
    assert web._npm_audit_outcome(1, network_output)[0] == 0
    assert node._npm_audit_outcome(1, vulnerability_output, 1, 2)[0] == "FAIL"
    assert web._npm_audit_outcome(1, vulnerability_output)[0] == 1


def test_node_and_web_npm_audit_timeouts_are_bounded() -> None:
    node = _load_runner_at(
        "OPC_UA_Clients/Release1/IJT_Node_Client/run_all_tests.py",
        "ijt_node_runner_npm_audit_timeout",
    )
    web = _load_runner_at(
        "OPC_UA_Clients/Release2/IJT_Web_Client/run_all_tests.py",
        "ijt_web_client_runner_npm_audit_timeout",
    )

    assert node._NPM_AUDIT_TIMEOUT_SECONDS == 15
    assert web._NPM_AUDIT_TIMEOUT_SECONDS == 15


def test_optional_import_typing_guard_passes_current_files() -> None:
    result = _runner._check_optional_import_typing()

    assert result.status == "PASS"
    assert result.detail == "10 file(s) verified"


def test_optional_import_typing_guard_detects_unsuppressed_requests(monkeypatch) -> None:
    class _FakeRunnerPath:
        def exists(self) -> bool:
            return True

        def relative_to(self, root):
            return Path("fake/run_all_tests.py")

        def read_text(self, encoding: str) -> str:
            return "def check():\n    import requests\n"

    monkeypatch.setattr(_runner, "_OPTIONAL_IMPORT_GUARD_PATHS", (_FakeRunnerPath(),))

    result = _runner._check_optional_import_typing()

    assert result.status == "FAIL"
    assert result.detail == "1 optional import typing issue(s)"


def test_optional_import_typing_guard_detects_forward_annotation_reimport(monkeypatch) -> None:
    class _FakeScriptPath:
        def exists(self) -> bool:
            return True

        def relative_to(self, root):
            return Path("fake/make_conformance_summary.py")

        def read_text(self, encoding: str) -> str:
            return "yaml: Any\ntry:\n    import yaml\nexcept ImportError:\n    yaml = None\n"

    monkeypatch.setattr(_runner, "_OPTIONAL_IMPORT_GUARD_PATHS", (_FakeScriptPath(),))

    result = _runner._check_optional_import_typing()

    assert result.status == "FAIL"
    assert result.detail == "1 optional import typing issue(s)"


def test_run_capture_forces_child_python_utf8(monkeypatch) -> None:
    captured: dict[str, str] = {}
    # Host agents (and some local sandboxes) may pre-set PIP_CACHE_DIR /
    # npm_config_cache / PYTHONIOENCODING; setdefault only fills when unset.
    monkeypatch.delenv("PIP_CACHE_DIR", raising=False)
    monkeypatch.delenv("npm_config_cache", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.delenv("PYTHONUTF8", raising=False)

    class _FakeProc:
        returncode = 0
        pid = 123

        def communicate(self, timeout=None):
            return b"ok", b""

    def _fake_popen(cmd, *, cwd, stdout, stderr, text, env, **kwargs):
        captured.update(env)
        assert stdout is subprocess.PIPE
        assert stderr is subprocess.PIPE
        assert text is False
        return _FakeProc()

    monkeypatch.setattr(_runner.subprocess, "Popen", _fake_popen)

    rc, output = _runner._run_captured(
        [sys.executable, "-c", "print('ok')"],
        cwd=_runner.REPO_ROOT,
    )

    assert rc == 0
    assert "ok" in output
    assert captured["PYTHONIOENCODING"] == "utf-8"
    assert captured["PYTHONUTF8"] == "1"
    assert captured["DOTNET_SKIP_FIRST_TIME_EXPERIENCE"] == "1"
    assert captured["DOTNET_CLI_TELEMETRY_OPTOUT"] == "1"
    assert captured["DOTNET_NOLOGO"] == "1"
    assert captured["DOTNET_ADD_GLOBAL_TOOLS_TO_PATH"] == "0"
    assert captured["DOTNET_GENERATE_ASPNET_CERTIFICATE"] == "false"
    assert captured["MSBUILDDISABLENODEREUSE"] == "1"
    assert captured["UseSharedCompilation"] == "false"
    assert Path(captured["npm_config_cache"]).parts[-3:] == ("tmp", "runner-env", "npm-cache")
    assert captured["npm_config_update_notifier"] == "false"
    assert Path(captured["PIP_CACHE_DIR"]).parts[-3:] == ("tmp", "runner-env", "pip-cache")


def test_node_runner_subprocess_env_disables_npm_update_notifier(monkeypatch) -> None:
    module = _load_runner_at(
        "OPC_UA_Clients/Release1/IJT_Node_Client/run_all_tests.py",
        "ijt_node_runner_npm_env",
    )
    captured: dict[str, str] = {}

    class _FakeCompleted:
        returncode = 0
        stdout = "ok"

    def _fake_run(cmd, *, cwd, env, check, stdout=None, stderr=None, text=None):
        captured.update(env)
        assert cwd == str(module._PROJECT_DIR)
        assert check is False
        assert stderr is subprocess.STDOUT
        return _FakeCompleted()

    monkeypatch.setattr(module.subprocess, "run", _fake_run)

    rc, stdout = module._run(["npm", "--version"], capture_stdout=True)

    assert rc == 0
    assert stdout == "ok"
    assert captured["npm_config_cache"] == str(module._PROJECT_DIR / "tmp" / "npm-cache")
    assert captured["npm_config_update_notifier"] == "false"


def test_node_runner_npm_ci_starts_from_clean_install_state(monkeypatch) -> None:
    module = _load_runner_at(
        "OPC_UA_Clients/Release1/IJT_Node_Client/run_all_tests.py",
        "ijt_node_runner_npm_clean_cache",
    )
    test_root = module._PROJECT_DIR / "tmp" / "unit-test-npm-clean-state"
    if test_root.exists():
        module._force_rmtree(test_root)
    try:
        cache = test_root / "npm-cache"
        stale_entry = cache / "_cacache" / "tmp" / "stale"
        stale_entry.parent.mkdir(parents=True)
        stale_entry.write_text("stale", encoding="utf-8")
        node_modules = test_root / "node_modules"
        stale_module = node_modules / "node-opcua-nodeset-ua" / "dist"
        stale_module.mkdir(parents=True)
        monkeypatch.setattr(module, "_NPM_CACHE", cache)
        monkeypatch.setattr(module, "_NODE_MODULES", node_modules)

        def _fake_run(cmd):
            assert cmd == [module._NPM, "ci", *module._NPM_INSTALL_FLAGS]
            assert cache.exists()
            assert not stale_entry.exists()
            assert not stale_module.exists()
            return 0, ""

        monkeypatch.setattr(module, "_run", _fake_run)

        result = module._step_npm_ci()

        assert result.status == "PASS"
    finally:
        if test_root.exists():
            module._force_rmtree(test_root)


def test_node_runner_cleanup_removes_runner_npm_cache() -> None:
    module = _load_runner_at(
        "OPC_UA_Clients/Release1/IJT_Node_Client/run_all_tests.py",
        "ijt_node_runner_npm_cleanup",
    )
    test_root = module._PROJECT_DIR / "tmp" / "unit-test-npm-cleanup"
    if test_root.exists():
        module._force_rmtree(test_root)
    try:
        cache = test_root / "tmp" / "npm-cache"
        (cache / "_cacache").mkdir(parents=True)

        module._cleanup_caches(test_root)

        assert not cache.exists()
    finally:
        if test_root.exists():
            module._force_rmtree(test_root)


def test_ci_csharp_jobs_do_not_use_blocking_nuget_cache() -> None:
    import yaml

    workflow_path = _runner.REPO_ROOT / ".github" / "workflows" / "ci.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))

    for job_name in ("csharp-unit", "csharp-vuln"):
        steps = workflow["jobs"][job_name]["steps"]
        step_names = [step.get("name", "") for step in steps]
        assert "Cache NuGet Packages" not in step_names
        assert not any(step.get("uses", "").startswith("actions/cache") for step in steps)
        assert "Restore NuGet Packages" in step_names


def test_root_feature_worker_count_can_be_overridden_for_ci(monkeypatch) -> None:
    monkeypatch.setenv("IJT_PLAYWRIGHT_FEATURE_WORKERS", "2")
    runner = _load_runner_at("run_all_tests.py", "ijt_root_runner_feature_workers")

    assert runner.WEB_CLIENT_E2E_FEATURE_WORKERS == 2


def test_root_feature_worker_count_handles_empty_env_var(monkeypatch) -> None:
    """Regression: integration.yml matrix passes IJT_PLAYWRIGHT_FEATURE_WORKERS=''
    for non-feature suites (e.g. ``${{ matrix.feature_workers || '' }}``).
    ``int(os.getenv(name, default))`` returns '' on set-but-empty vars and
    crashes the module at import time, taking down every Web Client live job."""
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("IJT_PLAYWRIGHT_FEATURE_WORKERS", "")
    runner = _load_runner_at("run_all_tests.py", "ijt_root_runner_feature_workers_empty")

    assert runner.WEB_CLIENT_E2E_FEATURE_WORKERS == 4


def test_root_feature_worker_count_handles_whitespace_env_var(monkeypatch) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("IJT_PLAYWRIGHT_FEATURE_WORKERS", "   ")
    runner = _load_runner_at("run_all_tests.py", "ijt_root_runner_feature_workers_ws")

    assert runner.WEB_CLIENT_E2E_FEATURE_WORKERS == 4


def test_root_feature_worker_count_defaults_to_one_in_ci(monkeypatch) -> None:
    monkeypatch.delenv("IJT_PLAYWRIGHT_FEATURE_WORKERS", raising=False)
    monkeypatch.setenv("CI", "true")
    runner = _load_runner_at("run_all_tests.py", "ijt_root_runner_feature_workers_ci")

    assert runner.WEB_CLIENT_E2E_FEATURE_WORKERS == 1


def test_root_int_env_helper_rejects_garbage(monkeypatch) -> None:
    monkeypatch.setenv("IJT_SUITE_TIMEOUT", "not-a-number")

    with pytest.raises(ValueError, match="IJT_SUITE_TIMEOUT must be an integer"):
        _load_runner_at("run_all_tests.py", "ijt_root_runner_int_env_garbage")


def test_ci_web_client_splits_local_phase1_runner_by_language_lane() -> None:
    workflow = (_runner.REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    web_jobs = workflow.split("  web-client-python:", 1)[1].split("  console-client:", 1)[0]

    assert "python run_all_tests.py --phase1-python" in web_jobs
    assert "python run_all_tests.py --phase1-js" in web_jobs
    assert "results-web-client-python" in workflow
    assert "results-web-client-js" in workflow
    assert "python -m pytest tests/python/unit" not in web_jobs
    assert "npx vitest run --coverage" not in web_jobs
    assert "steps.web_python_runner.outcome" in web_jobs
    assert "steps.web_js_runner.outcome" in web_jobs
    assert "IJT_NPM_AUDIT_MODE: offline" in web_jobs


def test_ci_npm_audit_outages_are_advisory_but_findings_still_block() -> None:
    workflow = (_runner.REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    node_job = workflow.split("  node-client:", 1)[1].split("  docker-smoke:", 1)[0]
    private_workflow = (
        _runner.REPO_ROOT / ".github" / "workflows" / "internal-private-envelope.yml"
    ).read_text(encoding="utf-8")

    assert "--audit-level=high" in node_job
    assert "--fetch-timeout=10000" in node_job
    assert "audit_rc=$?" in node_job
    assert 'exit "$audit_rc"' in node_job
    assert "advisory endpoint remained unavailable" in node_job
    assert "IJT_NPM_AUDIT_MODE: offline" in private_workflow


def test_private_envelope_sync_uses_separate_tokens_and_non_force_pushes() -> None:
    import yaml

    workflow = yaml.safe_load(
        (_runner.REPO_ROOT / ".github" / "workflows" / "internal-private-envelope.yml").read_text(
            encoding="utf-8"
        )
    )
    job = workflow["jobs"]["private-envelope-validation"]
    checkout = next(
        step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["persist-credentials"] is False
    assert "token" not in checkout["with"]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {
        "group": "private-envelope-validation",
        "cancel-in-progress": False,
    }
    assert job["permissions"] == {"contents": "write", "pull-requests": "write"}
    sync = next(
        step
        for step in job["steps"]
        if step.get("name") == "Validate and sync latest Envelope main"
    )
    script = sync["run"]
    commands = script.replace("\\\n", " ")
    push = next(line for line in commands.splitlines() if "push origin" in line)
    assert "http.https://github.com/.extraheader=${PUSH_AUTH}" in push
    assert 'echo "::add-mask::${PUSH_AUTH#AUTHORIZATION: basic }"' in script
    assert 'echo "::add-mask::${PUSH_AUTH}"' in script
    assert not re.search(r"--force(?:-with-lease)?\b", script)
    assert "set -euo pipefail" in script
    assert "|| exit 0" not in script
    assert '|| echo "::warning::' not in script


def test_ci_actionlint_download_verifies_sha256_before_extract() -> None:
    import yaml

    workflow = yaml.safe_load(
        (_runner.REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    install = next(
        step
        for step in workflow["jobs"]["actionlint"]["steps"]
        if step.get("name") == "Install actionlint"
    )
    script = install["run"]
    assert re.search(r'ACTIONLINT_SHA256="[0-9a-f]{64}"', script)
    assert "sha256sum -c -" in script
    assert script.index("sha256sum -c -") < script.index("tar xzf actionlint.tar.gz")


def test_private_envelope_sync_validates_exact_pin_and_reuses_existing_work() -> None:
    import yaml

    workflow = yaml.safe_load(
        (_runner.REPO_ROOT / ".github" / "workflows" / "internal-private-envelope.yml").read_text(
            encoding="utf-8"
        )
    )
    steps = workflow["jobs"]["private-envelope-validation"]["steps"]
    sync = next(
        step for step in steps if step.get("name") == "Validate and sync latest Envelope main"
    )
    script = sync["run"]
    checkout = 'checkout --detach "${LATEST_SHA}"'
    validation = "python run_all_tests.py --suite web-client-static-js --private-modules require"
    assert 'fetch --no-tags origin "${LATEST_SHA}"' in script
    assert script.index(checkout) < script.index(validation) < script.index("gh pr list")
    assert script.index("gh pr list") < script.index("git commit")
    assert 'if [ "${REMOTE_PIN}" != "${LATEST_SHA}" ]; then' in script
    assert script.index("REMOTE_PIN=") < script.index("gh pr create")
    assert script.index('if [ "${REMOTE_PIN}" != "${LATEST_SHA}" ]; then') < script.index(
        "Synchronization PR #${OPEN_PR} is already open."
    )
    assert "--remote --checkout" not in script


@pytest.mark.parametrize(
    ("scenario", "succeeds"), [("matching", True), ("different", False), ("missing", False)]
)
def test_private_envelope_existing_pr_checks_pin_before_reuse(
    tmp_path: Path, workflow_bash: str, scenario: str, succeeds: bool
) -> None:
    import yaml

    workflow = yaml.safe_load(
        (_runner.REPO_ROOT / ".github" / "workflows" / "internal-private-envelope.yml").read_text(
            encoding="utf-8"
        )
    )
    step = next(
        step
        for step in workflow["jobs"]["private-envelope-validation"]["steps"]
        if step.get("name") == "Validate and sync latest Envelope main"
    )
    mock_commands = r"""
python() { :; }
gh() {
  [[ "$*" == "pr list "* ]] || return 99
  echo 7
}
git() {
  printf '%s\n' "$*" >> git-attempts.txt
  case "$*" in
    *"ls-remote --heads origin "*)
      if [ "$MOCK_SCENARIO" != "missing" ]; then
        printf '%s\trefs/heads/mock-branch\n' "$MOCK_BRANCH_SHA"
      fi ;;
    "rev-parse "*)
      if [ "$MOCK_SCENARIO" = "different" ]; then
        echo "$MOCK_BRANCH_SHA"
      else
        echo "$LATEST_SHA"
      fi ;;
    *"fetch --no-tags "*|*"checkout --detach "*) return 0 ;;
    *) echo "Unexpected mock git command: $*" >&2; return 99 ;;
  esac
}
"""
    result = subprocess.run(
        [workflow_bash, "-c", mock_commands + step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_REPOSITORY": "example/repository",
            "GH_TOKEN": "mock-token",
            "GH_APP_TOKEN": "mock-app-token",
            "LATEST_SHA": "a" * 40,
            "MOCK_BRANCH_SHA": "b" * 40,
            "MOCK_SCENARIO": scenario,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (result.returncode == 0) is succeeds, result.stdout + result.stderr
    commands = (tmp_path / "git-attempts.txt").read_text()
    assert "push origin" not in commands
    assert "commit -m" not in commands
    if succeeds:
        assert "rev-parse " in commands
        assert "Synchronization PR #7 is already open" in result.stdout
    else:
        assert "::error::" in result.stdout


def test_dependency_security_workflow_separates_monitoring_and_release_policy() -> None:
    workflow = (_runner.REPO_ROOT / ".github" / "workflows" / "dependency-security.yml").read_text(
        encoding="utf-8"
    )

    assert "pull_request:" in workflow
    assert "schedule:" in workflow
    assert "workflow_dispatch:" in workflow
    assert re.search(r"actions/dependency-review-action@[0-9a-f]{40}\b", workflow)
    assert "fail-on-severity: high" in workflow
    assert "python run_precommit_all.py --audits-only" in workflow
    assert "'strict' || 'offline'" in workflow
    assert re.search(r"actions/upload-artifact@[0-9a-f]{40}\b", workflow)
    assert "contents: read" in workflow


def test_ci_web_client_docker_smoke_uses_immutable_stack_without_remote_cache() -> None:
    workflow = (_runner.REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    docker_job = workflow.split("  docker-smoke:", 1)[1].split("  csharp-unit:", 1)[0]

    assert "docker-compose.smoke.yml" in docker_job
    assert "cache-from:" not in docker_job
    assert "cache-to:" not in docker_job


def test_integration_web_client_docker_exports_cache_only_from_trusted_main() -> None:
    import yaml

    workflow_path = _runner.REPO_ROOT / ".github" / "workflows" / "integration.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    builds = [
        step
        for step in workflow["jobs"]["webclient-docker"]["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    ]
    assert {step["with"]["target"] for step in builds} == {"test", "production"}
    for step in builds:
        scope = f"webclient-docker-{step['with']['target']}"
        assert step["with"]["cache-from"] == f"type=gha,scope={scope}"
        assert step["with"]["cache-to"] == (
            "${{ github.event_name != 'pull_request' && github.ref == 'refs/heads/main' "
            f"&& 'type=gha,scope={scope},mode=max' || '' }}}}"
        )


def test_integration_docker_scopes_keep_server_consumers_and_web_targets_separate() -> None:
    import yaml

    workflow = yaml.safe_load(
        (_runner.REPO_ROOT / ".github" / "workflows" / "integration.yml").read_text(
            encoding="utf-8"
        )
    )
    jobs = workflow["jobs"]
    server_builds = [
        step["with"]
        for step in jobs["server-smoke-docker"]["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    ]
    assert len(server_builds) == 2
    server_cache = server_builds[0]["cache-from"]
    assert all(build["cache-from"] == server_cache for build in server_builds)
    assert next(build["cache-to"] for build in server_builds if "cache-to" in build).startswith(
        f"{server_cache},"
    )
    for name in ("csharp-client-opcua-security", "console-client-opcua-security"):
        build = next(
            step["with"]
            for step in jobs[name]["steps"]
            if step.get("uses", "").startswith("docker/build-push-action@")
        )
        assert build["cache-from"] == server_cache
    caches = {server_cache}
    caches.update(
        step["with"]["cache-from"]
        for step in jobs["webclient-docker"]["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    )
    assert len(caches) == 3
    assert all("scope=" in cache for cache in caches)


@pytest.mark.parametrize("workflow_name", ["ci", "integration", "build-browser-ci-image"])
def test_docker_builds_do_not_upload_implicit_build_records(workflow_name: str) -> None:
    import yaml

    workflow = yaml.safe_load(
        (_runner.REPO_ROOT / ".github" / "workflows" / f"{workflow_name}.yml").read_text(
            encoding="utf-8"
        )
    )
    builds = 0
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if not step.get("uses", "").startswith("docker/build-push-action@"):
                continue
            builds += 1
            effective_env = {
                **workflow.get("env", {}),
                **job.get("env", {}),
                **step.get("env", {}),
            }
            assert effective_env.get("DOCKER_BUILD_RECORD_UPLOAD") == "false"
    assert builds > 0


def test_integration_web_client_uses_split_live_and_browser_matrices() -> None:
    import yaml

    workflow_path = _runner.REPO_ROOT / ".github" / "workflows" / "integration.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    live_rows = workflow["jobs"]["live-webclient"]["strategy"]["matrix"]["include"]
    browser_rows = workflow["jobs"]["live-webclient-browser"]["strategy"]["matrix"]["include"]
    live_suites = {row["suite"] for row in live_rows}
    browser_suites = {row["suite"] for row in browser_rows}

    assert live_suites == {
        "web-client-live-opcua-direct",
        "web-client-live-websocket-api",
        "web-client-live-websocket-connection",
    }
    assert browser_suites == {
        "web-client-e2e-smoke",
        "web-client-e2e-features",
        "web-client-e2e-regression",
    }
    assert workflow["jobs"]["live-webclient"]["runs-on"] == "windows-latest"
    assert workflow["jobs"]["live-webclient-browser"]["runs-on"] == "ubuntu-latest"

    workflow_text = workflow_path.read_text(encoding="utf-8")
    assert 'python run_all_tests.py --suite "${{ matrix.suite }}" --verbose' in workflow_text
    assert "OPC_UA_Clients/Release2/IJT_Web_Client/tests/python/integration/" not in workflow_text
    assert "results-live-webclient-${{ matrix.suite }}" in workflow_text
    integration_report = _INTEGRATION_REPORT_SCRIPT.read_text(encoding="utf-8")
    assert "all-results/results-live-webclient-web-client-e2e-*/**/*.xml" in integration_report
    assert "Cache Playwright browsers" not in workflow_text
    assert "npx playwright install --with-deps chromium" not in workflow_text


def test_integration_web_client_features_are_sharded() -> None:
    import yaml

    workflow_path = _runner.REPO_ROOT / ".github" / "workflows" / "integration.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    browser_webclient = workflow["jobs"]["live-webclient-browser"]
    rows = browser_webclient["strategy"]["matrix"]["include"]
    feature_rows = [row for row in rows if row.get("suite") == "web-client-e2e-features"]

    assert [row.get("feature_shard") for row in feature_rows] == ["1/2", "2/2"]
    assert [row.get("shard_suffix") for row in feature_rows] == ["-shard-1of2", "-shard-2of2"]
    assert [row.get("feature_workers") for row in feature_rows] == [None, None]
    assert [row.get("label") for row in feature_rows] == [
        "Browser Features (1/2)",
        "Browser Features (2/2)",
    ]
    assert len({row["shard_suffix"] for row in feature_rows}) == 2
    assert workflow["jobs"]["report"]["needs"].count("live-webclient") == 1
    assert workflow["jobs"]["report"]["needs"].count("live-webclient-browser") == 1
    assert "live-webclient-shard" not in workflow["jobs"]["report"]["needs"]


def test_integration_web_client_e2e_jobs_run_on_stock_ubuntu_runner() -> None:
    """Browser e2e must run inside the owned ijt-browser-ci image with --network=none.

    History: a job-level ``container: image: mcr.microsoft.com/playwright:...``
    block once ran every browser suite, but a job-level container image is
    pulled by GitHub *before* any workflow step runs, so a transient registry
    outage took the whole job down with no in-job retry. The owned
    ``ghcr.io/.../ijt-browser-ci`` image is resolved to the reviewed
    ``image-pin.json`` digest and wired into this job via a step-level
    ``docker run --network=none``, so pull + run + diagnostics all happen
    inside steps the job controls end-to-end. This
    regression gate prevents re-introducing a job-level ``container:`` block,
    re-introducing live ``npx playwright install --with-deps`` on the host
    runner, or moving e2e onto Windows-hosted Chromium.
    """
    import yaml

    workflow_path = _runner.REPO_ROOT / ".github" / "workflows" / "integration.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))

    for job_name, job in workflow["jobs"].items():
        rows = job.get("strategy", {}).get("matrix", {}).get("include", [])
        e2e_rows = [
            row
            for row in rows
            if isinstance(row, dict) and row.get("suite", "").startswith("web-client-e2e-")
        ]
        if not e2e_rows:
            continue

        assert job_name == "live-webclient-browser"
        assert job["runs-on"] == "ubuntu-latest"
        assert job["timeout-minutes"] == 45, (
            "live-webclient-browser must leave overhead above the root runner's "
            "30-minute web-client-e2e-regression timeout; otherwise GitHub can "
            "kill the job before the runner emits diagnostics and artifacts."
        )
        assert "container" not in job, (
            "live-webclient-browser must not use a job-level container image: "
            "GitHub pulls container-job images before any step runs, so a "
            "registry outage takes the whole job down with no in-job retry. "
            "The job uses a step-level `docker run` against the owned "
            "ijt-browser-ci image instead."
        )
        assert job.get("permissions", {}).get("packages") == "read", (
            "live-webclient-browser must declare `permissions: packages: read` "
            "to authenticate against GHCR for the ijt-browser-ci pull."
        )

        # Image identity is provided by the resolve-browser-image job via
        # `needs:` + an explicit output expression. The legacy in-job resolver
        # step (which polled GHCR tags with a 10-minute blind budget and
        # raced the producer workflow) is intentionally gone.
        needs = job.get("needs")
        if isinstance(needs, str):
            needs = [needs]
        assert "resolve-browser-image" in (needs or []), (
            "live-webclient-browser must declare `needs: resolve-browser-image` "
            "so image identity flows through one execution DAG, not through "
            "cross-workflow tag polling."
        )

        steps = job["steps"]
        step_names = [step.get("name") or step.get("uses", "") for step in steps]
        assert "Resolve IJT Browser CI image reference (digest-qualified)" not in step_names, (
            "The in-job resolver step was deleted in the Browser CI "
            "synchronization commit. Image identity now comes from "
            "needs.resolve-browser-image.outputs.image_ref."
        )
        assert "Pull IJT Browser CI image (3-attempt retry)" not in step_names, (
            "The 3-attempt retry pull step is deleted; resolve-browser-image "
            "already pulled and validated the digest on its runner, so the "
            "matrix job only needs a per-runner cache warm-up pull."
        )

        login_index = next(
            index
            for index, step in enumerate(steps)
            if step.get("uses", "").startswith("docker/login-action@")
        )
        pull_index = step_names.index(
            "Pull IJT Browser CI image (digest from resolve-browser-image)"
        )
        assert login_index < pull_index, (
            "docker login must happen before the per-runner cache warm-up pull."
        )

        assert not any(
            step.get("uses", "").startswith("actions/setup-python@") for step in steps
        ), (
            "setup-python is baked into the ijt-browser-ci image; the host "
            "runner must not install its own Python."
        )
        assert not any(step.get("uses", "").startswith("actions/setup-node@") for step in steps), (
            "setup-node is baked into the ijt-browser-ci image; the host "
            "runner must not install its own Node."
        )

        pull_step = steps[pull_index]
        pull_body = pull_step["run"]
        # Cache warm-up pull must consume the resolver's digest-qualified
        # image_ref via env, never re-derive it from a tag.
        assert (
            pull_step.get("env", {}).get("IMG")
            == "${{ needs.resolve-browser-image.outputs.image_ref }}"
        ), "Pull step must source IMG from the resolve-browser-image job output."
        assert "@sha256:[0-9a-f]{64}" in pull_body, (
            "Pull step must guard that IMG is digest-qualified."
        )
        assert 'docker pull "$IMG"' in pull_body

        login_step = next(
            step for step in steps if step.get("uses", "").startswith("docker/login-action@")
        )
        assert login_step.get("with", {}).get("registry") == "ghcr.io"

        run_step = next(
            step
            for step in steps
            if step.get("name") == "Run Web Client browser e2e suite (offline, --network=none)"
        )
        # The image fed to docker run is the resolver's job output. Critical
        # invariant: it does not come from a step-output produced inside this
        # job (which is what enabled the historical race).
        assert (
            run_step.get("env", {}).get("IMG")
            == "${{ needs.resolve-browser-image.outputs.image_ref }}"
        ), (
            "Run step's IMG must come from needs.resolve-browser-image.outputs.image_ref, "
            "not from a step-output side effect."
        )
        run_body = run_step["run"]
        assert "docker run" in run_body
        assert "--network=none" in run_body
        assert '--user "$(id -u):$(id -g)"' in run_body
        assert '-v "${GITHUB_WORKSPACE}:/workspace"' in run_body
        assert "PIP_NO_INDEX=1" in run_body
        assert "npm_config_offline=true" in run_body
        assert "IS_DOCKER=true" in run_body, (
            "The in-container Web runner must use the baked Docker Python "
            "environment instead of creating a local CI-mode .venv."
        )
        assert "SKIP_VENV_INSTALL=1" in run_body
        assert "PLAYWRIGHT_BROWSERS_PATH=/ms-playwright" in run_body
        assert "python run_all_tests.py --suite" in run_body
        for required_env in (
            "GITHUB_RUN_ID",
            "GITHUB_RUN_ATTEMPT",
            "GITHUB_SHA",
            "GITHUB_REPOSITORY",
            "GITHUB_SERVER_URL",
        ):
            assert required_env in run_body, (
                f"Run step must propagate {required_env} into the container so "
                "in-container reports/summaries can stamp the run identity."
            )

        assert not any("Install setup-python OS helper" in name for name in step_names), (
            "The lsb-release helper step was only needed for the slim Playwright "
            "container image and must not be reintroduced."
        )
        assert not any("npx playwright install" in (step.get("run") or "") for step in steps), (
            "Live `npx playwright install --with-deps` on the host runner is "
            "forbidden; Chromium + deps are baked into the ijt-browser-ci image."
        )


@pytest.mark.parametrize("workflow_name", ["ci", "codeql"])
def test_merge_gate_workflows_do_not_path_filter_pull_requests(workflow_name: str) -> None:
    import yaml

    workflow_path = _runner.REPO_ROOT / ".github" / "workflows" / f"{workflow_name}.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True, {}))
    assert triggers["pull_request"]["branches"] == ["main"]
    assert "paths" not in triggers["pull_request"]
    assert "paths-ignore" not in triggers["pull_request"]


@pytest.mark.parametrize("workflow_name", ["ci", "codeql"])
def test_main_push_filters_keep_test_backed_markdown_eligible(workflow_name: str) -> None:
    from fnmatch import fnmatchcase

    import yaml

    workflow = yaml.safe_load(
        (_runner.REPO_ROOT / ".github" / "workflows" / f"{workflow_name}.yml").read_text(
            encoding="utf-8"
        )
    )
    triggers = workflow.get("on", workflow.get(True, {}))
    ignored = triggers["push"].get("paths-ignore", [])
    for path in (
        "README.md",
        "docs/TEST_TIERS.md",
        "docs/DEVELOPMENT.md",
        "docs/SKILLS.md",
        "tests/reporting/fixtures/expected/ci_summary.md",
        "OPC_UA_Clients/Release2/IJT_Test_Client/tests/unit/reporting/fixtures/expected/report.md",
    ):
        assert not any(fnmatchcase(path, pattern) for pattern in ignored), path


@pytest.mark.parametrize("workflow_name", ["codeql", "dependency-security"])
def test_security_workflows_cancel_superseded_prs_without_grouping_other_runs(
    workflow_name: str,
) -> None:
    import yaml

    workflow_path = _runner.REPO_ROOT / ".github" / "workflows" / f"{workflow_name}.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    concurrency = workflow["concurrency"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert concurrency["group"] == (
        f"{workflow_name}-${{{{ github.event_name }}}}-"
        "${{ github.event.pull_request.number || github.run_id }}"
    )


def test_integration_filters_cover_runtime_dependencies_not_unrelated_workflows() -> None:
    from fnmatch import fnmatchcase

    import yaml

    workflow = yaml.safe_load(
        (_runner.REPO_ROOT / ".github" / "workflows" / "integration.yml").read_text(
            encoding="utf-8"
        )
    )
    triggers = workflow.get("on", workflow.get(True, {}))
    dependencies = {
        "run_all_tests.py",
        "scripts/tool_bootstrap.py",
        "scripts/runner_ownership.py",
        "scripts/ensure_hadolint.py",
        ".hadolint.yaml",
        ".python-version",
        ".nvmrc",
        ".uv-version",
        "pyproject.toml",
        "uv.lock",
        ".github/scripts/compute_browser_image_fingerprint.py",
        ".github/scripts/update_browser_ci_image_pin.py",
    }
    for job in workflow["jobs"].values():
        for item in [job, *job.get("steps", [])]:
            dependency = item.get("uses", "").removeprefix("./")
            if dependency.startswith(".github/workflows/"):
                dependencies.add(dependency)
            elif dependency.startswith(".github/actions/"):
                dependencies.add(f"{dependency}/action.yml")
    for event in ("push", "pull_request"):
        paths = triggers[event]["paths"]
        for dependency in dependencies:
            assert any(fnmatchcase(dependency, pattern) for pattern in paths), dependency
        for unrelated in (
            ".github/workflows/maintenance-retention.yml",
            ".github/workflows/codeql.yml",
            ".github/workflows/dependency-security.yml",
            ".github/workflows/internal-private-envelope.yml",
        ):
            assert not any(fnmatchcase(unrelated, pattern) for pattern in paths), unrelated


@pytest.fixture
def workflow_bash() -> str:
    bash = shutil.which("bash")
    if os.name == "nt":
        candidates = (
            Path(shutil.which("git") or "").parent.parent / "bin" / "bash.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
        )
        bash = next((str(candidate) for candidate in candidates if candidate.is_file()), None)
    if bash is None:
        pytest.skip("Bash is required to execute Linux workflow scripts")
    return bash


@pytest.mark.parametrize(
    ("scenario", "expected_ids", "succeeds"),
    [
        ("closed", ["11", "15"], True),
        ("dry-run", [], True),
        ("active", [], True),
        ("reopened", [], True),
        ("denied", ["11"], False),
        ("gone", ["11", "15"], True),
        ("not-gone", ["11"], False),
        ("invalid-count", [], False),
        ("unknown-state", [], False),
        ("invalid-recheck", [], False),
        ("aged", ["11", "13", "15"], True),
        ("active-aged", ["13"], True),
    ],
)
def test_maintenance_cache_cleanup_executes_with_mock_api(
    tmp_path: Path, workflow_bash: str, scenario: str, expected_ids: list[str], succeeds: bool
) -> None:
    from datetime import UTC, datetime, timedelta

    import yaml

    workflow = yaml.safe_load(
        (_runner.REPO_ROOT / ".github" / "workflows" / "maintenance-retention.yml").read_text(
            encoding="utf-8"
        )
    )
    step = next(
        step
        for step in workflow["jobs"]["retention"]["steps"]
        if step.get("name") == "Delete closed-PR and stale Actions caches"
    )
    accessed = datetime.now(UTC).isoformat()
    old_accessed = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    records = "\n".join(
        f"{cache_id}\tkey-{cache_id}\t{ref}\t"
        f"{old_accessed if scenario.endswith('aged') and cache_id in (11, 13, 15) else accessed}"
        "\t1024"
        for cache_id, ref in (
            (11, "refs/pull/8/merge"),
            (12, "refs/pull/9/merge"),
            (13, "refs/heads/main"),
            (14, "refs/tags/v1.0"),
            (15, "refs/pull/8/head"),
        )
    )
    mock_api = r"""
mktemp() { printf '%s' 'cache-records.tsv'; }
sleep() { :; }
gh() {
  [ "$1" = "api" ] || return 99
  if [ "$2" = "-X" ]; then
    [ "$3" = "DELETE" ] || return 99
    printf '%s\n' "${4##*/}" >> delete-attempts.txt
    case "$MOCK_SCENARIO" in
      denied) echo 'gh: Must have admin rights (HTTP 403)' >&2; return 1 ;;
      gone|not-gone) echo 'gh: Not Found (HTTP 404)' >&2; return 1 ;;
    esac
    return 0
  fi
  case "$2" in
    */actions/runs\?*)
      case "$MOCK_SCENARIO" in
        active|active-aged) echo 1 ;;
        invalid-count) echo null ;;
        *) echo 0 ;;
      esac ;;
    */actions/caches)
      if [[ "$*" == *"--method GET"* ]]; then
        [[ "$*" == *"-f ref=refs/pull/8/"* ]] || return 99
        if [ "$MOCK_SCENARIO" = "not-gone" ]; then echo 11; fi
      else
        printf '%s\n' "$MOCK_CACHE_RECORDS"
      fi ;;
    */pulls/8)
      count=0
      if [ -f pr-reads.txt ]; then read -r count < pr-reads.txt; fi
      printf '%s\n' "$((count + 1))" > pr-reads.txt
      if [ "$MOCK_SCENARIO" = "unknown-state" ]; then
        echo null
      elif [ "$MOCK_SCENARIO" = "invalid-recheck" ] && [ "$count" -gt 0 ]; then
        echo null
      elif [ "$MOCK_SCENARIO" = "reopened" ] && [ "$count" -gt 0 ]; then
        echo open
      else
        echo closed
      fi ;;
    */pulls/9) echo open ;;
    *) echo "Unexpected mock API request: $*" >&2; return 99 ;;
  esac
}
"""
    result = subprocess.run(
        [workflow_bash, "-c", mock_api + step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_REPOSITORY": "example/repository",
            "GITHUB_STEP_SUMMARY": "summary.md",
            "CACHE_MAX_AGE_DAYS": "14",
            "DRY_RUN": "true" if scenario == "dry-run" else "false",
            "MOCK_SCENARIO": scenario,
            "MOCK_CACHE_RECORDS": records,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (result.returncode == 0) is succeeds, result.stdout + result.stderr
    attempts = tmp_path / "delete-attempts.txt"
    observed_ids = attempts.read_text().splitlines() if attempts.exists() else []
    assert observed_ids == expected_ids
    if not succeeds:
        assert "::error::" in result.stdout
    elif scenario == "dry-run":
        assert "[DRY RUN] Would delete cache 11" in result.stdout
        assert "No caches were deleted" in (tmp_path / "summary.md").read_text()
    elif scenario == "gone":
        assert "Cache 11 was already removed" in result.stdout


def test_codeql_workflow_display_name_preserves_required_contexts() -> None:
    import yaml

    workflow_path = _runner.REPO_ROOT / ".github" / "workflows" / "codeql.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))

    assert workflow["name"] == "Security — CodeQL"
    assert set(workflow["jobs"]) == {"analyze"}
    analyze = workflow["jobs"]["analyze"]
    assert analyze["name"] == "Analyze (${{ matrix.language }})"
    assert analyze["strategy"]["matrix"]["language"] == [
        "csharp",
        "python",
        "javascript",
    ]
    assert any(
        step.get("uses", "").startswith("github/codeql-action/analyze@")
        for step in analyze["steps"]
        if isinstance(step, dict)
    )


def test_compatibility_smoke_workflow_is_schedule_only_matrix_detection() -> None:
    import yaml

    workflow_path = (
        _runner.REPO_ROOT / ".github" / "workflows" / "web-client-compatibility-smoke.yml"
    )
    workflow_text = workflow_path.read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    triggers = workflow.get("on", workflow.get(True, {}))

    assert workflow["name"] == "Web Client — Browser Compatibility Smoke"
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "30 4 * * *"}]
    assert "push" not in triggers
    assert "pull_request" not in triggers

    permissions = workflow["permissions"]
    assert permissions["contents"] == "read"
    assert permissions["issues"] == "write"
    assert permissions.get("contents") != "write"

    jobs = workflow["jobs"]
    assert set(jobs) == {"web-client-compatibility-smoke"}
    job = jobs["web-client-compatibility-smoke"]
    assert job["name"] == "Web Client — Browser Compatibility Smoke"
    assert job["runs-on"] == "${{ matrix.os }}"
    assert job["defaults"]["run"]["shell"] == "pwsh"
    assert job["strategy"]["fail-fast"] is False
    matrix_rows = job["strategy"]["matrix"]["include"]
    assert matrix_rows == [{"os": "windows-latest", "browser": "msedge"}]
    assert {row["os"] for row in matrix_rows} <= {"windows-latest"}
    browsers = {row["browser"] for row in matrix_rows}
    assert browsers <= {"msedge"}
    assert not browsers & {"firefox", "webkit", "safari"}

    steps = job["steps"]
    assert not any(
        step.get("continue-on-error") is True for step in steps if isinstance(step, dict)
    )
    upload_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Upload Web Client — Browser Compatibility Smoke results"
    )
    issue_close_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Close recovered compatibility smoke issue"
    )
    summary_index = next(
        index for index, step in enumerate(steps) if step.get("name") == "Render run summary"
    )
    summary_step = steps[summary_index]
    summary_run = summary_step["run"]
    assert summary_index > upload_index
    assert summary_index > issue_close_index
    assert summary_step["if"] == "always()"
    assert summary_step["shell"] == "pwsh"
    assert "GITHUB_STEP_SUMMARY" in summary_run
    assert (
        "OPC_UA_Clients/Release2/IJT_Web_Client/test-results/playwright-compatibility-smoke.xml"
        in summary_step["env"]["JUNIT_PATH"]
    )
    assert "### Specs" in summary_run
    assert "### Environment" in summary_run
    assert "## Web Client — Browser Compatibility Smoke - " in summary_run
    assert "Status: results unavailable." in summary_run
    assert "Status: failed - $failed of $total specs failed." in summary_run
    assert "Status: passed - all $total specs passed." in summary_run
    assert "results-web-client-compatibility-smoke-$($env:MATRIX_OS)-$($env:MATRIX_BROWSER)" in (
        summary_run
    )
    run_commands = "\n".join(
        step.get("run", "")
        for step in steps
        if isinstance(step, dict) and isinstance(step.get("run"), str)
    )
    assert "--compatibility-smoke-only" in run_commands
    assert "msedge.exe" in run_commands
    assert "VersionInfo.ProductVersion" in run_commands
    assert "& $edge --version" not in run_commands
    assert "gh issue list" in run_commands
    assert "gh issue create" in run_commands
    assert "gh issue comment" in run_commands
    assert "gh issue close" in run_commands
    assert "[Web Client Compatibility Smoke] $env:MATRIX_OS / $env:MATRIX_BROWSER" in run_commands
    assert "[Web Client — Browser Compatibility Smoke]" not in run_commands
    for forbidden_expression in (
        "${{ matrix.",
        "${{ steps.browser_probe.outputs.",
        "${{ github.workflow",
        "${{ github.sha",
        "${{ github.server_url",
        "${{ github.repository",
        "${{ github.run_id",
    ):
        assert forbidden_expression not in run_commands
    for forbidden in (
        "[L" + "2 Compat]",
        "legacy " + "fallback",
        "L" + "2 Compatibility",
        "L" + "2 Edge Compat",
    ):
        assert forbidden not in workflow_text


def test_phase_6_7_docs_do_not_keep_rejected_or_removed_workflow_terms() -> None:
    glossary = (
        _runner.REPO_ROOT
        / "OPC_UA_Clients"
        / "Release2"
        / "IJT_Test_Client"
        / "docs"
        / "REPORT_GLOSSARY.md"
    ).read_text(encoding="utf-8")
    root_skills = (_runner.REPO_ROOT / "docs" / "SKILLS.md").read_text(encoding="utf-8")
    test_tiers = (_runner.REPO_ROOT / "docs" / "TEST_TIERS.md").read_text(encoding="utf-8")
    web_skills = (
        _runner.REPO_ROOT / "OPC_UA_Clients" / "Release2" / "IJT_Web_Client" / "docs" / "SKILLS.md"
    ).read_text(encoding="utf-8")

    assert "CI — Required Checks" not in glossary
    assert "New display name (Phase 2)" not in glossary
    assert "CodeQL Analysis" not in glossary
    assert "Security — CodeQL" in glossary
    assert "Web Client — Browser Compatibility Smoke" in glossary
    assert "[Web Client Compatibility Smoke]" in glossary

    for text in (root_skills, web_skills):
        assert "matching PR/SHA" not in text
        assert "dependency-input updates" not in text
        assert "reviewed" in text
        assert "image-pin.json" in text
        assert "Web Client — Browser Compatibility Smoke" in text
        assert "[Web Client Compatibility Smoke]" in text

    assert "LiveIntegrationTests` × 15" not in test_tiers
    assert "C# live integration tests" in test_tiers
    assert "Web Client — Browser Compatibility Smoke" in test_tiers
    assert "[Web Client Compatibility Smoke]" in test_tiers


def test_compatibility_smoke_playwright_scope_is_two_edge_specs_only() -> None:
    web_root = _runner.REPO_ROOT / "OPC_UA_Clients" / "Release2" / "IJT_Web_Client"
    l1_config = (web_root / "playwright.config.mjs").read_text(encoding="utf-8")
    smoke_config = (web_root / "playwright.compatibility-smoke.config.mjs").read_text(
        encoding="utf-8"
    )
    spec_dir = web_root / "tests" / "e2e-compatibility-smoke"
    spec_files = sorted(path.name for path in spec_dir.glob("*.spec.mjs"))

    assert "testDir: './tests/e2e'" in l1_config
    assert "e2e-compatibility-smoke" not in l1_config

    assert "testDir: './tests/e2e-compatibility-smoke'" in smoke_config
    assert re.search(r"retries:\s*0", smoke_config)
    assert smoke_config.count("name: 'compatibility-smoke'") == 1
    assert re.findall(r"channel:\s*'([^']+)'", smoke_config) == ["msedge"]
    assert "chromium" in smoke_config
    assert "firefox" not in smoke_config
    assert "webkit" not in smoke_config
    assert "safari" not in smoke_config.lower()

    assert spec_files == [
        "edge-result-export-download-smoke.spec.mjs",
        "edge-result-import-filechooser-smoke.spec.mjs",
    ]
    test_count = sum(
        len(re.findall(r"\btest\(", (spec_dir / spec_file).read_text(encoding="utf-8")))
        for spec_file in spec_files
    )
    assert test_count == 2


def test_integration_report_surfaces_browser_feature_timings() -> None:
    report_script = _INTEGRATION_REPORT_SCRIPT.read_text(encoding="utf-8")

    assert "browser_feature_timings(" in report_script
    assert "results-live-webclient-web-client-e2e-features*/**/timing-latest.json" in report_script
    assert "Browser Feature Stage Timing" in report_script
    assert "pip-install" in report_script
    assert "npm-install" in report_script
    assert "playwright-install" in report_script
    assert "playwright-features" in report_script


def test_integration_report_surfaces_csharp_live_timings() -> None:
    report_script = _INTEGRATION_REPORT_SCRIPT.read_text(encoding="utf-8")

    assert "csharp_live_timings(" in report_script
    assert "results-csharp-live/**/*.trx" in report_script
    assert "UnitTestResult" in report_script
    assert "C# Live Timing Details" in report_script
    assert "#### Slowest C# Live Tests" in report_script


def test_integration_report_surfaces_job_durations() -> None:
    workflow = (_runner.REPO_ROOT / ".github" / "workflows" / "integration.yml").read_text(
        encoding="utf-8"
    )
    report_script = _INTEGRATION_REPORT_SCRIPT.read_text(encoding="utf-8")

    assert "actions: read" in workflow
    assert "GH_REPOSITORY:  ${{ github.repository }}" in workflow
    assert "GH_RUN_ID:      ${{ github.run_id }}" in workflow
    assert "GH_TOKEN:       ${{ github.token }}" in workflow
    assert 'REPORT_JOB_NAME: "📋 System Tests Report"' in workflow
    assert "def job_durations(path):" in report_script
    assert "excluding this report job" in report_script
    assert "name == report_job_name" in report_script
    assert "### ⏱️ Performance Hotspots" in report_script
    assert "Bottleneck Spotlight" in report_script
    assert "current workflow run jobs API" in report_script
    assert "Missing timing data" in report_script
    assert "omitted rather than estimated" in report_script
    assert "🏁" in report_script


def test_integration_report_uses_count_baseline_and_skip_drift_warnings() -> None:
    import json

    baseline_path = _runner.REPO_ROOT / "tests" / "baselines" / "integration-test-counts.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    report_script = _INTEGRATION_REPORT_SCRIPT.read_text(encoding="utf-8")

    assert baseline["schema_version"] == 2
    expected_suites = {
        "sd_smoke",
        "wd_py",
        "wd_js",
        "tc_smoke",
        "tc_tests",
        "wc_live",
        "wc_browser",
        "con_live",
        "cs_live",
    }
    assert set(baseline["suites"]) == expected_suites
    assert baseline["drift_policy"]["mode"] == "minimum"
    assert baseline["drift_policy"]["growth_warn_percent"] == 25
    assert baseline["drift_policy"]["growth_warn_absolute"] == 50
    for key in expected_suites:
        entry = baseline["suites"][key]
        assert isinstance(entry["label"], str)
        assert isinstance(entry["min_tests"], int)
        assert entry["min_tests"] > 0
        assert isinstance(entry["skipped"], int)
        assert entry["skipped"] >= 0
        assert isinstance(entry["skip_tolerance"], int)
        assert entry["skip_tolerance"] >= 0
    assert "load_integration_baseline(" in report_script
    assert "format_count_delta(" in report_script
    assert 'return "" if delta == 0 else f" ({delta:+d})"' in report_script
    assert "def integration_drift_warnings(baseline, suite_counts, run_id):" in report_script
    assert 'E("GH_RUN_ID", "")' in report_script
    assert "must_not_skip_failures(" in report_script
    assert "skip_policy_failures" in report_script
    assert "#### Skip Policy Failures" in report_script
    assert "smoke and unit suites" in report_script
    assert "sys.exit(1)" in report_script
    assert "tests/baselines/integration-test-counts.json" in report_script
    assert "### ⚠️ Warnings and Baseline Checks" in report_script
    assert "skip drift" in report_script
    assert "suite collection drift" in report_script
    assert "tests may have disappeared" in report_script
    assert "unusually large increase" in report_script
    assert "drift_policy" in report_script
    assert "tests/tools/update_integration_baseline.py --run" in report_script
    assert "--suite {key}" in report_script


def test_update_integration_baseline_helper_is_guarded() -> None:
    helper = _runner.REPO_ROOT / "tests" / "tools" / "update_integration_baseline.py"
    text = helper.read_text(encoding="utf-8")
    module = _load_runner_at(
        "tests/tools/update_integration_baseline.py",
        "ijt_update_integration_baseline",
    )
    baseline = {
        "suites": {
            "wd_py": {
                "label": "Web Client - Docker Python Unit",
                "tests": 680,
                "skipped": 0,
            }
        }
    }

    assert "--run" in text
    assert "--suite" in text
    assert "--allow-decrease" in text
    assert "gh" in text
    assert "run" in text
    assert "download" in text
    assert "ARTIFACT_SPECS" in text
    assert "conclusion" in text
    assert "success" in text
    assert "System Tests — Live OPC UA, Browser, Docker, Conformance" in text
    assert "would decrease" in text
    assert "captured_from_run" in text
    assert set(module.ARTIFACT_SPECS) == {
        "sd_smoke",
        "wd_py",
        "wd_js",
        "tc_smoke",
        "tc_tests",
        "wc_live",
        "wc_browser",
        "con_live",
        "cs_live",
    }
    with pytest.raises(SystemExit, match="would decrease"):
        module._apply_update(
            baseline,
            {"tests": 679, "skipped": 0},
            run_id="123",
            captured_at="2026-05-11T20:33:34Z",
            suite="wd_py",
            allow_decrease=False,
        )
    updated = module._apply_update(
        baseline,
        {"tests": 681, "skipped": 0},
        run_id="123",
        captured_at="2026-05-11T20:33:34Z",
        suite="wd_py",
        allow_decrease=False,
    )
    assert updated["suites"]["wd_py"]["tests"] == 681
    assert updated["captured_from_run"] == 123


def test_web_client_live_suite_has_no_runtime_skip_calls() -> None:
    live_tests = (
        _runner.REPO_ROOT
        / "OPC_UA_Clients"
        / "Release2"
        / "IJT_Web_Client"
        / "tests"
        / "python"
        / "live"
        / "test_opcua_methods.py"
    ).read_text(encoding="utf-8")

    assert "pytest.skip(" not in live_tests
    assert "REGRESSION_RESULT_EVENT_JOINT" not in live_tests
    assert "REGRESSION_JOINT_" not in live_tests
    assert "_browse_tool_product_instance_uri" in live_tests
    assert "GetJointList must return at least one usable JointId" in live_tests
    assert "StartSelectedJoining can" in live_tests
    assert "ResultMetaData.ProcessingTimes" in live_tests


def test_console_client_live_suite_discovers_joint_ids_without_hidden_xfail() -> None:
    live_tests = (
        _runner.REPO_ROOT
        / "OPC_UA_Clients"
        / "Release2"
        / "IJT_Console_Client"
        / "tests"
        / "live"
        / "test_opcua_live_console.py"
    ).read_text(encoding="utf-8")

    assert "pytest.xfail(" not in live_tests
    assert "REGRESSION_JOINT_" not in live_tests
    assert "GetJointList must return at least one usable JointId" in live_tests
    assert "ProductInstanceUri must be configured on this server" in live_tests


def test_web_regression_discovers_product_and_joint_ids_before_joint_flow() -> None:
    source = (
        _runner.REPO_ROOT
        / "OPC_UA_Clients"
        / "Release2"
        / "IJT_Web_Client"
        / "scripts"
        / "run_regression.py"
    ).read_text(encoding="utf-8")

    assert 'send_recv("read product instance uri")' in source
    assert "PRODUCT_ID_OVERRIDE or discovered_product_id or DEFAULT_PRODUCT_ID" in source
    assert "GetJointList" in source
    assert "discovered_joint_ids" in source
    assert "JOINT_1_OVERRIDE = os.getenv" in source


def test_web_client_e2e_suite_has_no_runtime_skip_calls() -> None:
    e2e_root = (
        _runner.REPO_ROOT / "OPC_UA_Clients" / "Release2" / "IJT_Web_Client" / "tests" / "e2e"
    )
    offenders = [
        path.relative_to(e2e_root).as_posix()
        for path in e2e_root.glob("*.mjs")
        if "test.skip(" in path.read_text(encoding="utf-8")
    ]

    assert offenders == []


def test_ci_report_uses_declared_coverage_thresholds() -> None:
    report_script = _CI_REPORT_SCRIPT.read_text(encoding="utf-8")
    expected_header = (
        "| Component | Validation Scope | Test Cases | Skipped | Coverage / Threshold |"
    )

    assert expected_header in report_script
    assert "def cov(pct, threshold=None, job_result=None):" in report_script
    assert "COVERAGE_GATES" in report_script
    assert "cov(web_cov, gate['web-client-python'], web_py_r)" in report_script
    assert "cov(web_js_cov, gate['web-client-js'], web_js_r)" in report_script
    assert "cov(con_cov, gate['console-client'], con_r)" in report_script
    assert "cov(nod_cov, gate['node-client'], nod_r)" in report_script
    assert "cov(cs_cov, gate['csharp-unit'], cs_u_r)" in report_script
    assert "cov(tc_cov, gate['test-client'], tc_r)" in report_script
    assert "coverage_warnings" in report_script
    assert "### ⚠️ Coverage Threshold Warnings" in report_script


def test_ci_pre_commit_gate_is_required_and_reported() -> None:
    import yaml

    workflow_path = _runner.REPO_ROOT / ".github" / "workflows" / "ci.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    workflow_text = workflow_path.read_text(encoding="utf-8")
    report_script = _CI_REPORT_SCRIPT.read_text(encoding="utf-8")

    assert "pre-commit" in workflow["jobs"]["report"]["needs"]
    assert "pre-commit" in workflow["jobs"]["all-required"]["needs"]
    pre_commit_env = workflow["jobs"]["pre-commit"]["env"]
    assert pre_commit_env["SKIP"] == (
        "eslint-node-client,css-node-client,eslint-web-client,stylelint-web-client,eslint-envelope,stylelint-envelope"
    )
    install_steps = [
        step
        for step in workflow["jobs"]["pre-commit"]["steps"]
        if step.get("name") == "Install pre-commit and root test dependencies"
    ]
    assert install_steps
    install_run = install_steps[0]["run"]
    assert '"pre-commit==4.5.1"' in install_run
    assert "-r" in install_run and "tests/requirements.txt" in install_run
    pre_commit_steps = workflow["jobs"]["pre-commit"]["steps"]
    assert not any(step.get("uses", "").startswith("actions/cache") for step in pre_commit_steps)
    config_path = _runner.REPO_ROOT / ".pre-commit-config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    local_hooks = next(repo for repo in config["repos"] if repo["repo"] == "local")["hooks"]
    workflow_guard = next(hook for hook in local_hooks if hook["id"] == "workflow-policy-guard")
    assert "^\\.pre-commit-config\\.yaml$" in workflow_guard["files"]
    assert "^tests/requirements\\.txt$" in workflow_guard["files"]
    assert "PC_RESULT:       ${{ needs.pre-commit.result }}" in workflow_text
    assert 'pc_r = E("PC_RESULT"' in report_script
    assert "Pre-commit Hooks" in report_script
    assert (
        "${{ needs.pre-commit.result }}"
        in workflow["jobs"]["all-required"]["steps"][0]["env"]["RESULTS"]
    )


def test_pre_commit_bandit_covers_python_surfaces() -> None:
    import yaml

    config_path = _runner.REPO_ROOT / ".pre-commit-config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    bandit_repo = next(
        repo for repo in config["repos"] if repo["repo"] == "https://github.com/PyCQA/bandit"
    )
    hooks = bandit_repo["hooks"]
    assert len(hooks) == 1
    hook = hooks[0]
    args = hook["args"]

    assert hook["name"] == "Bandit (Python SAST, Medium+)"
    assert hook["pass_filenames"] is False
    assert hook["files"] == r"(\.py$|^pyproject\.toml$|^\.pre-commit-config\.yaml$)"
    assert "-r" in args and "." in args
    assert "-c" in args and "pyproject.toml" in args
    assert "--severity-level" in args and "medium" in args

    root_pyproject = tomllib.loads((_runner.REPO_ROOT / "pyproject.toml").read_text())
    bandit_config = root_pyproject["tool"]["bandit"]
    exclude_dirs = set(bandit_config["exclude_dirs"])
    expected_globs = {
        "*/.venv/*",
        "*\\.venv\\*",
        "*/node_modules/*",
        "*\\node_modules\\*",
        "*/tmp/*",
        "*\\tmp\\*",
        "*/test-results/*",
        "*\\test-results\\*",
        "*OPC_UA_Clients/Release2/IJT_CSharp_Client/Types/*",
        "*OPC_UA_Clients\\Release2\\IJT_CSharp_Client\\Types\\*",
        "*OPC_UA_Servers/Release2/OPC_UA_IJT_Server_Simulator/*",
        "*OPC_UA_Servers\\Release2\\OPC_UA_IJT_Server_Simulator\\*",
        "*OPC_UA_Servers/Release2/OPC_UA_IJT_Server_Simulator_Linux/*",
        "*OPC_UA_Servers\\Release2\\OPC_UA_IJT_Server_Simulator_Linux\\*",
    }
    assert expected_globs <= exclude_dirs
    assert not any(path == "tests" for path in exclude_dirs)
    assert bandit_config["skips"] == ["B101"]


def test_report_jobs_install_reporting_requirements() -> None:
    import yaml

    workflow_paths = [
        _runner.REPO_ROOT / ".github" / "workflows" / "ci.yml",
        _runner.REPO_ROOT / ".github" / "workflows" / "integration.yml",
    ]
    for workflow_path in workflow_paths:
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        report_job = workflow["jobs"]["report"]
        install_step = next(
            step
            for step in report_job["steps"]
            if step.get("name") == "Install reporting dependencies"
        )
        install_run = install_step["run"]
        assert "-r reporting/requirements.txt" in install_run


def test_phase1_bandit_gates_are_medium_plus() -> None:
    console_runner = (_runner.CONSOLE_DIR / "run_all_tests.py").read_text(encoding="utf-8")
    test_client_runner = (_runner.TEST_CLIENT_DIR / "run_all_tests.py").read_text(encoding="utf-8")
    web_runner = (_runner.WEB_CLIENT_DIR / "run_all_tests.py").read_text(encoding="utf-8")
    server_runner = (_runner.SERVER_DIR / "run_all_tests.py").read_text(encoding="utf-8")

    for runner_text in (console_runner, test_client_runner, web_runner, server_runner):
        assert '"bandit"' in runner_text
        assert '"--severity-level"' in runner_text
        assert '"medium"' in runner_text
        assert "_BANDIT_CONFIG" in runner_text
        assert '/ "pyproject.toml"' in runner_text

    assert "if rc != 0:" in web_runner
    assert "def _check_bandit(results: list) -> None:" in server_runner
    assert "_check_bandit(results)" in server_runner


def test_workflows_do_not_depend_on_actions_cache_or_setup_caches() -> None:
    import yaml

    setup_actions = ("actions/setup-python@", "actions/setup-node@", "actions/setup-dotnet@")
    for workflow_path in (_runner.REPO_ROOT / ".github" / "workflows").glob("*.yml"):
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        for job_name, job in workflow.get("jobs", {}).items():
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                assert not uses.startswith("actions/cache"), (
                    f"{workflow_path.name} job '{job_name}' uses actions/cache. CI must not "
                    "depend on cache-service availability; install/restore commands are the "
                    "correctness gates."
                )
                if any(uses.startswith(action) for action in setup_actions):
                    step_with = step.get("with", {})
                    assert "cache" not in step_with, (
                        f"{workflow_path.name} job '{job_name}' uses built-in cache in {uses}. "
                        "Setup actions must only select toolchains; dependency install commands "
                        "own dependency resolution."
                    )
                    assert "cache-dependency-path" not in step_with


def test_ci_report_web_python_skip_budget_uses_expected_skip_identities() -> None:
    report_script = _CI_REPORT_SCRIPT.read_text(encoding="utf-8")

    assert '"web-client (Python)": 0' in report_script
    assert "expected_skip_names" in report_script
    assert "unexpected skips detected" in report_script
    assert "missing_expected_names" in report_script
    assert "expected skips not observed" in report_script


def test_csharp_phase1_filter_excludes_dedicated_live_and_security_suites() -> None:
    module = _load_runner_at(
        "OPC_UA_Clients/Release2/IJT_CSharp_Client/run_all_tests.py",
        "ijt_csharp_runner_phase1_filter",
    )

    assert "FullyQualifiedName!~LiveIntegration" in module._PHASE1_TEST_FILTER
    assert "Category!=Live" in module._PHASE1_TEST_FILTER
    assert "Category!=OpcUaSecurity" in module._PHASE1_TEST_FILTER
    assert module._OPCUA_SECURITY_TEST_FILTER == "Category=OpcUaSecurity"


def test_csharp_junit_writer_expands_trx_skip_details(tmp_path) -> None:
    module = _load_runner_at(
        "OPC_UA_Clients/Release2/IJT_CSharp_Client/run_all_tests.py",
        "ijt_csharp_runner_junit",
    )
    trx = tmp_path / "security.trx"
    trx.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">
  <Results>
    <UnitTestResult testName="IJT.Security.Passes"
        duration="00:00:01.5000000" outcome="Passed" />
    <UnitTestResult testName="IJT.Security.Skips"
        duration="00:00:00.0000000" outcome="NotExecuted">
      <Output>
        <ErrorInfo>
          <Message>server not reachable</Message>
        </ErrorInfo>
      </Output>
    </UnitTestResult>
    <UnitTestResult testName="IJT.Security.Fails"
        duration="00:00:00.1250000" outcome="Failed">
      <Output>
        <ErrorInfo>
          <Message>boom</Message>
          <StackTrace>stack line</StackTrace>
        </ErrorInfo>
      </Output>
    </UnitTestResult>
  </Results>
</TestRun>
""",
        encoding="utf-8",
    )
    result = module.StepResult(
        "OPC UA Security csharp-client-opcua-security-windows (windows)",
        "MATRIX",
        "FAIL",
        "1/3, 1 skipped",
        1.625,
        1,
        1,
        1,
        3,
        trx,
    )
    output = tmp_path / "junit.xml"

    module._write_junit_xml(output, [result])

    root = ET.parse(output).getroot()
    suite = root.find(".//testsuite")
    assert suite is not None
    assert suite.get("tests") == "3"
    assert suite.get("failures") == "1"
    assert suite.get("skipped") == "1"

    cases = {tc.get("name"): tc for tc in root.findall(".//testcase")}
    assert result.label not in cases
    skipped = cases["IJT.Security.Skips"].find("skipped")
    failure = cases["IJT.Security.Fails"].find("failure")
    assert skipped is not None
    assert skipped.get("message") == "server not reachable"
    assert failure is not None
    assert failure.get("message") == "boom"
    assert failure.text == "stack line"

    theory_name = (
        "IJT_CSharp_Client.Tests.OpcUaSecurityTests.UserName_WrongPassword_IsRejected"
        '(securityPolicyUri: "http://opcfoundation.org/UA/SecurityPolicy#Basic256")'
    )
    assert module._trx_classname(theory_name) == "IJT_CSharp_Client.Tests.OpcUaSecurityTests"


def test_csharp_phase2_live_tests_clear_phase1_only_flag(monkeypatch) -> None:
    module = _load_runner_at(
        "OPC_UA_Clients/Release2/IJT_CSharp_Client/run_all_tests.py",
        "ijt_csharp_runner_phase2_env",
    )
    captured: dict[str, dict[str, str]] = {}

    def _fake_run(cmd, *, cwd=module._PROJECT_DIR, env=None, capture_stdout=False):
        captured["env"] = env or {}
        return 0, ""

    monkeypatch.setattr(module, "_run", _fake_run)
    monkeypatch.setattr(module, "_parse_trx", lambda path: (1, 0, 0, 1))

    result = module._step_live_tests("opc.tcp://localhost:40464")

    assert result.status == "PASS"
    assert captured["env"]["IJT_PHASE1_ONLY"] == "false"
    assert captured["env"]["OPCUA_SERVER_URL"] == "opc.tcp://localhost:40464"


def test_csharp_managed_live_all_skipped_is_failure() -> None:
    module = _load_runner_at(
        "OPC_UA_Clients/Release2/IJT_CSharp_Client/run_all_tests.py",
        "ijt_csharp_runner_managed_live",
    )
    result = module.StepResult(
        "Live Tests",
        "PHASE 2",
        "PASS",
        "0/110, 110 skipped",
        1.0,
        passed=0,
        failed=0,
        skipped=110,
        total=110,
    )

    enforced = module._enforce_managed_live_coverage(result, "40464")

    assert enforced.status == "FAIL"
    assert enforced.detail == "0/110, 110 skipped (managed server unavailable)"


def test_ci_mode_flag_is_advertised_in_help() -> None:
    parser = _runner._build_parser()
    help_text = parser.format_help()

    assert "--ci-mode" in help_text
    assert "--opcua-security" in help_text
    assert "CI=1" in help_text


def test_ci_mode_flag_parses_independently_of_phase_flags() -> None:
    parser = _runner._build_parser()

    args = parser.parse_args(["--ci-mode"])
    assert args.ci_mode is True
    assert args.phase1 is False
    assert args.phase2 is False

    args = parser.parse_args(["--ci-mode", "--phase1"])
    assert args.ci_mode is True
    assert args.phase1 is True

    args = parser.parse_args(["--opcua-security", "--phase2"])
    assert args.opcua_security is True
    assert args.phase2 is True
    assert _runner._timing_mode(args) == "phase2+opcua-security"

    args = parser.parse_args(["--opcua-security"])
    assert args.opcua_security is True
    assert _runner._timing_mode(args) == "full+opcua-security"


def test_opcua_security_flag_rejects_invalid_combinations(capsys) -> None:
    parser = _runner._build_parser()

    args = parser.parse_args(["--phase1", "--opcua-security"])
    with pytest.raises(SystemExit) as excinfo:
        _runner._validate_suite_arg(parser, args)
    assert excinfo.value.code == 2
    assert "--opcua-security requires a full run or --phase2" in capsys.readouterr().err

    args = parser.parse_args(
        ["--suite", "csharp-client-opcua-security-windows", "--opcua-security"]
    )
    with pytest.raises(SystemExit) as excinfo:
        _runner._validate_suite_arg(parser, args)
    assert excinfo.value.code == 2
    assert "--opcua-security is not needed with --suite" in capsys.readouterr().err


def test_ci_mode_flag_sets_ci_env_for_child_runners(monkeypatch, capsys) -> None:
    """--ci-mode must inject CI=1 into the environment so client subrunners
    take their CI codepath. Without this, bugs that only fail in GitHub Actions
    cannot be reproduced locally."""
    import os as _os

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py", "--ci-mode", "--list"])
    monkeypatch.setattr(
        _runner, "_cleanup_caches", lambda *args: pytest.fail("--list must not clean the checkout")
    )

    rc = _runner.main()
    captured = capsys.readouterr()

    assert rc == 0
    assert _os.environ.get("CI") == "1"
    # --list still works in ci-mode
    assert "Phase 1a static/unit suites" in captured.out

    monkeypatch.delenv("CI", raising=False)


def test_delegate_to_runner_inherits_forced_ci_env(monkeypatch) -> None:
    captured: dict[str, str] = {}

    def _fake_run_captured(cmd, *, cwd, timeout, env, label):
        captured.update(env)
        return 0, "child ok\n"

    monkeypatch.setenv("CI", "1")
    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="repo-hygiene",
        runner_dir=_runner.REPO_ROOT,
        phase_args=["--list"],
        label="root runner probe",
    )

    assert result.ok is True
    assert captured["CI"] == "1"


def test_ci_mode_not_set_without_flag(monkeypatch, capsys) -> None:
    import os as _os

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py", "--list"])
    monkeypatch.setattr(
        _runner, "_cleanup_caches", lambda *args: pytest.fail("--list must not clean the checkout")
    )

    rc = _runner.main()
    capsys.readouterr()

    assert rc == 0
    assert _os.environ.get("CI") is None


def test_delegate_to_runner_actual_web_skip_log_pattern_never_passes(capsys) -> None:
    """Fallback log parser must propagate [SKIP] stage lines as SKIP and exit 1."""
    child_output = (
        "TEST SUMMARY\n"
        "=================================================================\n"
        "  [SKIP]  docker-unit                         exit=0\n"
        "         ^ Docker daemon OSType could not be determined\n"
        "\n"
        "  Total time: 10.1s\n"
        "  ALL STAGES SKIPPED — no tests executed\n"
    )

    result = _runner._resolve_delegated_outcome(
        name="web-client-docker-unit",
        rc=0,
        out=child_output,
        duration=10.1,
        structured=None,
        structured_error=None,
        expected_stages=("docker-unit",),
        require_structured=False,
    )

    assert result.status is _runner.SuiteStatus.SKIPPED
    assert result.skipped is True
    assert result.incomplete is False
    assert result.counts == "1 check skipped"
    assert _runner._test_outcome_counts_from_detail(result.counts) == {}
    assert result.notes == ["docker-unit: Docker daemon OSType could not be determined"]

    rc = _runner._print_summary([result], total_time=10.1)
    summary_out = capsys.readouterr().out
    assert rc == 1
    assert "SKIP" in summary_out
    assert "ALL TESTS PASSED" not in summary_out
    assert "NOT FULLY VALIDATED" in summary_out
    assert "Docker daemon OSType could not be determined" in summary_out


def test_delegate_to_runner_missing_web_result_artifact_fails_closed(monkeypatch, capsys) -> None:
    """Contract-capable Web runs must NEVER pass when IJT_CHILD_RESULT_FILE is missing."""
    # Even if stdout contains a passing setup stage like `versions`, missing the
    # required structured artifact must fail closed as INCOMPLETE (exit 1).
    setup_only_output = (
        "TEST SUMMARY\n"
        "=================================================================\n"
        "  [PASS]  versions                            exit=0  0.1s\n"
        "  ALL TESTS PASSED\n"
    )
    monkeypatch.setattr(_runner, "_run_captured", lambda *_a, **_kw: (0, setup_only_output))

    result = _runner._delegate_to_runner(
        name="web-client-docker-unit",
        runner_dir=_runner.WEB_CLIENT_DIR,
        phase_args=["--docker-unit-only"],
        label="webclient runner (docker-unit-only)",
    )

    assert result.status is _runner.SuiteStatus.INCOMPLETE
    assert result.incomplete is True
    assert any("missing required child result artifact" in note for note in result.notes)
    assert _runner._print_summary([result], total_time=0.1) == 1
    assert "ALL TESTS PASSED" not in capsys.readouterr().out


def test_delegate_to_runner_consumes_structured_child_result_with_token(monkeypatch) -> None:
    """Per-invocation IJT_CHILD_RESULT_FILE with matching token drives 4-state contract."""
    seen_tokens: list[str] = []

    def _fake_run_captured(_cmd, *, cwd, timeout, env, label):
        token = env["IJT_CHILD_RUN_TOKEN"]
        seen_tokens.append(token)
        payload = {
            "schema_version": 1,
            "runner": "web-client",
            "run_token": token,
            "mode": "docker-unit-only",
            "status": "skipped",
            "exit_code": 0,
            "stages": [
                {
                    "name": "docker-unit",
                    "status": "skipped",
                    "optional": False,
                    "exit_code": 0,
                    "notes": [
                        "Docker daemon OSType could not be determined "
                        "(docker info timed out after 20s)"
                    ],
                }
            ],
        }
        Path(env["IJT_CHILD_RESULT_FILE"]).write_text(json.dumps(payload), encoding="utf-8")
        return 0, "quiet child output\n"

    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="web-client-docker-unit",
        runner_dir=_runner.WEB_CLIENT_DIR,
        phase_args=["--docker-unit-only"],
        label="webclient runner (docker-unit-only)",
    )

    assert len(seen_tokens) == 1 and seen_tokens[0]
    assert result.status is _runner.SuiteStatus.SKIPPED
    assert result.counts == "1 check skipped"
    assert _runner._test_outcome_counts_from_detail(result.counts) == {}
    assert "docker info timed out after 20s" in result.notes[0]


def test_delegate_to_runner_structured_optional_skips_preserve_pass(monkeypatch) -> None:
    """Optional/cached stage skips alongside passed stages and test counts must remain PASS."""

    def _fake_run_captured(_cmd, *, cwd, timeout, env, label):
        payload = {
            "schema_version": 1,
            "runner": "web-client",
            "run_token": env["IJT_CHILD_RUN_TOKEN"],
            "mode": "phase1-js",
            "status": "passed",
            "exit_code": 0,
            "stages": [
                {
                    "name": "versions",
                    "status": "passed",
                    "optional": False,
                    "exit_code": 0,
                    "notes": [],
                },
                {
                    "name": "npm-install",
                    "status": "skipped",
                    "optional": True,
                    "exit_code": 0,
                    "notes": ["node_modules already present"],
                },
                {
                    "name": "js-lint",
                    "status": "passed",
                    "optional": False,
                    "exit_code": 0,
                    "notes": [],
                },
                {
                    "name": "js-unit",
                    "status": "passed",
                    "optional": False,
                    "exit_code": 0,
                    "notes": [],
                },
                {
                    "name": "private-module-static",
                    "status": "skipped",
                    "optional": True,
                    "exit_code": 0,
                    "notes": ["optional private Envelope module not checked out"],
                },
            ],
        }
        Path(env["IJT_CHILD_RESULT_FILE"]).write_text(json.dumps(payload), encoding="utf-8")
        return 0, "Tests  827 passed (827)\n"

    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="web-client-static-js",
        runner_dir=_runner.WEB_CLIENT_DIR,
        phase_args=["--phase1-js"],
        label="webclient runner (phase1-js)",
    )

    assert result.status is _runner.SuiteStatus.PASSED
    assert result.counts == "827 passed"


def test_delegate_to_runner_mixed_passed_and_required_skip_is_incomplete(
    monkeypatch, capsys
) -> None:
    """Mixed passed stage + skipped required stage must report INCOMPLETE and exit 1."""

    def _fake_run_captured(_cmd, *, cwd, timeout, env, label):
        payload = {
            "schema_version": 1,
            "runner": "web-client",
            "run_token": env["IJT_CHILD_RUN_TOKEN"],
            "mode": "docker-only",
            "status": "incomplete",
            "exit_code": 1,
            "stages": [
                {
                    "name": "docker-unit",
                    "status": "passed",
                    "optional": False,
                    "exit_code": 0,
                    "notes": [],
                },
                {
                    "name": "docker-smoke",
                    "status": "skipped",
                    "optional": False,
                    "exit_code": 0,
                    "notes": ["Docker daemon OSType could not be determined"],
                },
            ],
        }
        Path(env["IJT_CHILD_RESULT_FILE"]).write_text(json.dumps(payload), encoding="utf-8")
        return 1, "  [PASS]  docker-unit  exit=0  12.0s\n  [SKIP]  docker-smoke  exit=0\n"

    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="web-client-docker-smoke",
        runner_dir=_runner.WEB_CLIENT_DIR,
        phase_args=["--docker-only"],
        label="webclient runner (docker-only)",
    )

    assert result.status is _runner.SuiteStatus.INCOMPLETE
    assert result.incomplete is True
    assert result.counts == "1 check passed, 1 check skipped"
    assert any("docker-smoke" in note for note in result.notes)

    rc = _runner._print_summary([result], total_time=12.0)
    summary_out = capsys.readouterr().out
    assert rc == 1
    assert "INCOMPLETE" in summary_out
    assert "1 incomplete" in summary_out
    assert "ALL TESTS PASSED" not in summary_out


@pytest.mark.parametrize(
    ("raw_content", "expected_fragment"),
    [
        ("{not valid json", "malformed child result artifact"),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "runner": "web-client",
                    "mode": "docker-unit-only",
                    "run_token": "stale-token-from-earlier-run",
                    "status": "passed",
                    "exit_code": 0,
                    "stages": [{"name": "docker-unit", "status": "passed", "exit_code": 0}],
                }
            ),
            "stale or mismatched child result run_token",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "runner": "other-runner",
                    "mode": "docker-unit-only",
                    "run_token": "__MATCH__",
                    "status": "passed",
                    "exit_code": 0,
                    "stages": [{"name": "docker-unit", "status": "passed", "exit_code": 0}],
                }
            ),
            "runner mismatch",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "runner": "web-client",
                    "mode": "phase1-js",
                    "run_token": "__MATCH__",
                    "status": "passed",
                    "exit_code": 0,
                    "stages": [{"name": "docker-unit", "status": "passed", "exit_code": 0}],
                }
            ),
            "mode mismatch",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "runner": "web-client",
                    "mode": "docker-unit-only",
                    "run_token": "__MATCH__",
                    "status": "passed",
                    "exit_code": 0,
                    "stages": [{"name": "versions", "status": "passed", "exit_code": 0}],
                }
            ),
            "missing expected target stage(s): docker-unit",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "runner": "web-client",
                    "mode": "docker-unit-only",
                    "run_token": "__MATCH__",
                    "status": "passed",
                    "exit_code": 0,
                    "stages": [{"name": "docker-unit", "status": "passed", "exit_code": 2}],
                }
            ),
            "contradictory child stage 'docker-unit'",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "runner": "web-client",
                    "mode": "docker-unit-only",
                    "run_token": "__MATCH__",
                    "status": "passed",
                    "exit_code": 0,
                    "stages": [],
                }
            ),
            "0 stages",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "runner": "web-client",
                    "mode": "docker-unit-only",
                    "run_token": "__MATCH__",
                    "status": "passed",
                    "exit_code": 0,
                    "stages": [
                        {
                            "name": "docker-unit",
                            "status": "skipped",
                            "exit_code": 0,
                            "notes": ["no daemon"],
                        }
                    ],
                }
            ),
            "contradictory child output",
        ),
    ],
)
def test_delegate_to_runner_rejects_malformed_stale_and_contradictory_results(
    monkeypatch,
    raw_content: str,
    expected_fragment: str,
) -> None:
    """Malformed, stale-token, wrong-runner/mode/stage, or contradictory results must NEVER pass."""

    def _fake_run_captured(_cmd, *, cwd, timeout, env, label):
        content = raw_content.replace("__MATCH__", env["IJT_CHILD_RUN_TOKEN"])
        Path(env["IJT_CHILD_RESULT_FILE"]).write_text(content, encoding="utf-8")
        return 0, ""

    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="web-client-docker-unit",
        runner_dir=_runner.WEB_CLIENT_DIR,
        phase_args=["--docker-unit-only"],
        label="webclient runner (docker-unit-only)",
    )

    assert result.status is _runner.SuiteStatus.INCOMPLETE
    assert any(expected_fragment in note for note in result.notes)


def test_delegate_to_runner_preserves_skipped_on_coordinated_nonzero_child_exit(
    monkeypatch,
) -> None:
    """Coordinated child exit=1 with status='skipped' stays SKIPPED rather than conflating FAIL."""

    def _fake_run_captured(_cmd, *, cwd, timeout, env, label):
        payload = {
            "schema_version": 1,
            "runner": "web-client",
            "mode": "docker-unit-only",
            "run_token": env["IJT_CHILD_RUN_TOKEN"],
            "status": "skipped",
            "exit_code": 1,
            "stages": [
                {
                    "name": "docker-unit",
                    "status": "skipped",
                    "optional": False,
                    "exit_code": 0,
                    "notes": ["Docker daemon OSType could not be determined"],
                }
            ],
        }
        Path(env["IJT_CHILD_RESULT_FILE"]).write_text(json.dumps(payload), encoding="utf-8")
        return 1, "  [SKIP]  docker-unit  exit=0\n"

    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="web-client-docker-unit",
        runner_dir=_runner.WEB_CLIENT_DIR,
        phase_args=["--docker-unit-only"],
        label="webclient runner (docker-unit-only)",
    )

    assert result.status is _runner.SuiteStatus.SKIPPED
    assert result.skipped is True
    assert result.incomplete is False


def test_delegate_to_runner_performance_only_skipped_target_is_incomplete(monkeypatch) -> None:
    """Setup stages passing must not mask a skipped --performance-only target stage."""

    def _fake_run_captured(_cmd, *, cwd, timeout, env, label):
        payload = {
            "schema_version": 1,
            "runner": "web-client",
            "mode": "performance-only",
            "run_token": env["IJT_CHILD_RUN_TOKEN"],
            "status": "incomplete",
            "exit_code": 1,
            "stages": [
                {
                    "name": "versions",
                    "status": "passed",
                    "optional": False,
                    "exit_code": 0,
                    "notes": [],
                },
                {
                    "name": "npm-install",
                    "status": "skipped",
                    "optional": True,
                    "exit_code": 0,
                    "notes": ["node_modules already present"],
                },
                {
                    "name": "private-envelope-performance",
                    "status": "skipped",
                    "optional": False,
                    "exit_code": 0,
                    "notes": ["optional private Envelope performance fixtures not available"],
                },
            ],
        }
        Path(env["IJT_CHILD_RESULT_FILE"]).write_text(json.dumps(payload), encoding="utf-8")
        return 1, ""

    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="web-client-performance",
        runner_dir=_runner.WEB_CLIENT_DIR,
        phase_args=["--performance-only"],
        label="webclient runner (performance-only)",
    )

    assert result.status is _runner.SuiteStatus.INCOMPLETE
    assert any("private-envelope-performance" in note for note in result.notes)


def test_delegate_to_runner_silent_zero_exit_is_incomplete_not_pass(monkeypatch) -> None:
    """A zero exit code alone without verifiable test/stage results must not report PASS."""
    monkeypatch.setattr(_runner, "_run_captured", lambda *_a, **_kw: (0, "nothing executed\n"))

    result = _runner._delegate_to_runner(
        name="console-client-static",
        runner_dir=_runner.CONSOLE_DIR,
        phase_args=["--phase1"],
        label="console runner (phase1)",
    )

    assert result.status is _runner.SuiteStatus.INCOMPLETE
    assert result.incomplete is True
    assert any("without verifiable" in note for note in result.notes)


def test_delegate_to_runner_failure_precedence_on_contradictory_zero_exit(monkeypatch) -> None:
    """Failure markers in structured result or logs must win even if child exited 0."""
    child_output = (
        "  [PASS]  docker-unit  exit=0  5.0s\n"
        "  [FAIL]  docker-smoke  exit=1  2.0s\n"
        "         ^ compose healthcheck failed\n"
    )
    monkeypatch.setattr(_runner, "_run_captured", lambda *_a, **_kw: (0, child_output))

    result = _runner._delegate_to_runner(
        name="web-client-docker-smoke",
        runner_dir=_runner.WEB_CLIENT_DIR,
        phase_args=["--docker-smoke-only"],
        label="webclient runner (docker-smoke-only)",
    )

    assert result.status is _runner.SuiteStatus.FAILED
    assert result.ok is False
    assert result.skipped is False
    assert result.incomplete is False
    assert any("contradictory child output" in note for note in result.notes)


@pytest.mark.parametrize(
    ("stdout_text", "expected_status"),
    [
        ("SOME TESTS FAILED — review output above\n", _runner.SuiteStatus.FAILED),
        ("1 failed, 18 passed in 2.10s\n", _runner.SuiteStatus.FAILED),
        ("200 passed in 5.00s\n1 failed, 18 passed in 1.00s\n", _runner.SuiteStatus.FAILED),
        ("200 passed in 5.00s\nTests  1 failed | 826 passed (827)\n", _runner.SuiteStatus.FAILED),
        ("200 passed in 5.00s\nPassed: 10, Failed: 1, Skipped: 0\n", _runner.SuiteStatus.FAILED),
        (
            "200 passed in 5.00s\nResult: PASS  passed=3  failed=1  skipped=0\n",
            _runner.SuiteStatus.FAILED,
        ),
        ("Result: FAIL   Checks: 1 passed, 1 failed, 0 skipped\n", _runner.SuiteStatus.FAILED),
        ("INCOMPLETE — 1 required stage skipped\n", _runner.SuiteStatus.INCOMPLETE),
        ("ALL STAGES SKIPPED — no tests executed\n", _runner.SuiteStatus.INCOMPLETE),
    ],
)
def test_delegate_to_runner_structured_pass_rejected_when_output_contradicts(
    monkeypatch,
    stdout_text: str,
    expected_status: _runner.SuiteStatus,
) -> None:
    """Structured status='passed' must NEVER override failure or non-pass child output."""

    def _fake_run_captured(_cmd, *, cwd, timeout, env, label):
        payload = {
            "schema_version": 1,
            "runner": "web-client",
            "mode": "docker-unit-only",
            "run_token": env["IJT_CHILD_RUN_TOKEN"],
            "status": "passed",
            "exit_code": 0,
            "stages": [
                {
                    "name": "docker-unit",
                    "status": "passed",
                    "optional": False,
                    "exit_code": 0,
                    "notes": [],
                }
            ],
        }
        Path(env["IJT_CHILD_RESULT_FILE"]).write_text(json.dumps(payload), encoding="utf-8")
        return 0, stdout_text

    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="web-client-docker-unit",
        runner_dir=_runner.WEB_CLIENT_DIR,
        phase_args=["--docker-unit-only"],
        label="webclient runner (docker-unit-only)",
    )

    assert result.status is expected_status
    assert any("contradictory child output" in note for note in result.notes)


def test_parallel_phase1_web_suites_use_isolated_results_directories(monkeypatch) -> None:
    """Concurrent Phase 1a/1b Web Client suites must not share or wipe each other's results."""
    calls: list[dict] = []

    def _fake_delegate_to_runner(**kwargs):
        calls.append(kwargs)
        return _runner.SuiteResult(kwargs["name"], True, 0.0)

    monkeypatch.setattr(_runner, "_delegate_to_runner", _fake_delegate_to_runner)

    assert _runner._suite_webclient_python_unit().ok
    assert _runner._suite_webclient_js_unit().ok
    assert _runner._suite_webclient_performance().ok

    result_dirs = [call["extra_env"]["IJT_WEB_TEST_RESULTS_DIR"] for call in calls]
    assert result_dirs == [
        str(_runner.WEB_CLIENT_RESULTS_DIR / "phase1-python"),
        str(_runner.WEB_CLIENT_RESULTS_DIR / "phase1-js"),
        str(_runner.WEB_CLIENT_RESULTS_DIR / "performance"),
    ]
    assert len(set(result_dirs)) == 3


def test_delegate_to_runner_defaults_isolated_web_results_dir_by_suite_name(monkeypatch) -> None:
    """Any root delegation to Web Client gets a suite-scoped results dir even without extra_env."""
    seen_env: dict[str, str] = {}

    def _fake_run_captured(_cmd, *, cwd, timeout, env, label):
        seen_env.update(env)
        payload = {
            "schema_version": 1,
            "runner": "web-client",
            "mode": "docker-smoke-only",
            "run_token": env["IJT_CHILD_RUN_TOKEN"],
            "status": "passed",
            "exit_code": 0,
            "stages": [
                {
                    "name": "docker-smoke",
                    "status": "passed",
                    "optional": False,
                    "exit_code": 0,
                    "notes": [],
                }
            ],
        }
        Path(env["IJT_CHILD_RESULT_FILE"]).write_text(json.dumps(payload), encoding="utf-8")
        return 0, "  [PASS]  docker-smoke  exit=0  1.0s\n"

    monkeypatch.setenv("IJT_WEB_TEST_RESULTS_DIR", str(_runner.WEB_CLIENT_RESULTS_DIR))
    monkeypatch.setattr(_runner, "_run_captured", _fake_run_captured)

    result = _runner._delegate_to_runner(
        name="web-client-custom-suite",
        runner_dir=_runner.WEB_CLIENT_DIR,
        phase_args=["--docker-smoke-only"],
        label="webclient runner (custom)",
    )

    assert result.status is _runner.SuiteStatus.PASSED
    assert seen_env["IJT_WEB_TEST_RESULTS_DIR"] == str(
        _runner.WEB_CLIENT_RESULTS_DIR / "web-client-custom-suite"
    )


@pytest.mark.parametrize(
    ("ok", "skipped", "incomplete", "expected_rc"),
    [
        (True, False, False, 0),
        (False, False, False, 1),
        (True, True, False, 1),
        (True, False, True, 1),
    ],
)
def test_explicit_suite_handles_all_four_states(
    monkeypatch,
    ok: bool,
    skipped: bool,
    incomplete: bool,
    expected_rc: int,
) -> None:
    suite = "web-client-docker-unit"
    result = _runner.SuiteResult(
        suite,
        ok,
        skipped=skipped,
        incomplete=incomplete,
        notes=["diagnostic detail"],
    )
    monkeypatch.setitem(
        _runner.SUITE_REGISTRY,
        suite,
        replace(_runner.SUITE_REGISTRY[suite], runner=lambda: result),
    )
    monkeypatch.setattr(sys, "argv", ["run_all_tests.py", "--suite", suite])
    monkeypatch.setattr(_runner, "_cleanup_caches", lambda *args: None)
    monkeypatch.setattr(_runner, "_configure_stdio_utf8", lambda: None)
    monkeypatch.setattr(_runner, "_check_tool", lambda *args: True)
    monkeypatch.setattr(_runner, "_find_cmd", lambda *args: None)
    monkeypatch.setattr(_runner, "_write_timing_artifacts", lambda *args: None)

    assert _runner.main() == expected_rc


def test_print_summary_full_run_exit_policy_and_failure_precedence(capsys) -> None:
    """Verify full-run exit policy across optional skips, required skips, incomplete, and fail."""
    # Legitimate optional test skips + optional GHA pre-flight skip preserve exit 0.
    optional_only = [
        _runner.SuiteResult(
            "GHA Zizmor (Security)", False, skipped=True, required=False, notes=["not installed"]
        ),
        _runner.SuiteResult(
            "test-client-live-specification-tests",
            True,
            counts="713 passed, 140 skipped",
        ),
    ]
    assert _runner._print_summary(optional_only, total_time=5.0) == 0
    out_opt = capsys.readouterr().out
    assert "ALL REQUIRED SUITES PASSED (1 optional skipped)" in out_opt

    # Required skip exits 1 and never prints ALL TESTS PASSED.
    req_skip = [
        _runner.SuiteResult("server-smoke", True, counts="10 passed"),
        _runner.SuiteResult(
            "web-client-docker-unit",
            True,
            skipped=True,
            required=True,
            counts="1 check skipped",
            notes=["docker-unit: Docker daemon OSType could not be determined"],
        ),
    ]
    assert _runner._print_summary(req_skip, total_time=5.0) == 1
    out_req = capsys.readouterr().out
    assert "NOT FULLY VALIDATED" in out_req
    assert "ALL TESTS PASSED" not in out_req

    # Failure takes precedence over incomplete and skipped suites.
    mixed_fail = [
        _runner.SuiteResult("server-smoke", False, notes=["boom"]),
        _runner.SuiteResult("web-client-docker-unit", True, incomplete=True, notes=["partial"]),
        _runner.SuiteResult("web-client-docker-smoke", True, skipped=True, notes=["no docker"]),
    ]
    assert _runner._print_summary(mixed_fail, total_time=5.0) == 1
    out_fail = capsys.readouterr().out
    assert "ONE OR MORE SUITES FAILED" in out_fail
    assert "1 incomplete" in out_fail


def test_root_docker_ostype_probe_retries_and_preserves_diagnostics(monkeypatch) -> None:
    calls = {"n": 0}
    monkeypatch.setattr(_runner.time, "sleep", lambda _s: None)

    class _Completed:
        def __init__(self, rc: int, stdout: str = "", stderr: str = "") -> None:
            self.returncode = rc
            self.stdout = stdout
            self.stderr = stderr

    def _flaky_then_linux(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _runner.subprocess.TimeoutExpired(cmd=["docker", "info"], timeout=20)
        return _Completed(0, stdout="linux\n")

    monkeypatch.setattr(_runner.subprocess, "run", _flaky_then_linux)
    assert _runner._docker_linux_engine_skip_note("docker") is None
    assert calls["n"] == 2

    # Nonzero exit retains actual stderr diagnostic instead of discarding it.
    monkeypatch.setattr(
        _runner.subprocess,
        "run",
        lambda *_a, **_kw: _Completed(
            1, stdout="linux", stderr="error during connect: pipe busy\n"
        ),
    )
    note = _runner._docker_linux_engine_skip_note("docker")
    assert note is not None
    assert "exited 1" in note
    assert "pipe busy" in note

    # Unexpected OSType is surfaced explicitly.
    monkeypatch.setattr(
        _runner.subprocess,
        "run",
        lambda *_a, **_kw: _Completed(0, stdout="freebsd\n"),
    )
    unexpected = _runner._docker_linux_engine_skip_note("docker")
    assert unexpected is not None
    assert "unexpected OSType" in unexpected
    assert "freebsd" in unexpected


def test_root_docker_preflight_acquires_cli_lock_before_probing(monkeypatch) -> None:
    import contextlib

    events: list[str] = []

    @contextlib.contextmanager
    def _fake_lock():
        events.append("lock-enter")
        try:
            yield
        finally:
            events.append("lock-exit")

    monkeypatch.setattr(_runner, "_docker_cli_exclusive", _fake_lock)
    monkeypatch.setattr(
        _runner,
        "_docker_daemon_running",
        lambda _docker: events.append("daemon-probe") or True,
    )
    monkeypatch.setattr(
        _runner,
        "_docker_linux_engine_skip_note",
        lambda _docker: events.append("ostype-probe") or None,
    )

    note, lock_err = _runner._docker_linux_preflight("docker")
    assert note is None
    assert lock_err is False
    assert events == ["lock-enter", "daemon-probe", "ostype-probe", "lock-exit"]


def test_output_has_failure_summary_ignores_benign_logs_and_retried_flaky_output() -> None:
    """Anchored scanner must not false-positive on diagnostic prose or retried Playwright output."""
    benign_outputs = [
        "INFO: Simulated 2 errors in 0.5s during reconnect test\n=== 18 passed in 1.20s ===\n",
        (
            "DEBUG: Connections Failed: 1 (retried and reconnected)\n"
            "Passed: 10, Failed: 0, Skipped: 0\n"
        ),
        "INFO: 1 failed login attempt rejected as expected\n  66 passed (45.2s)\n",
        "  1 flaky\n  66 passed (45.2s)\n",
        'assert "SOME TESTS FAILED" not in out\n=== 12 passed in 0.80s ===\n',
        "  Result: PASS  passed=11  warned=2  failed=0  incomplete=0  skipped=0\n",
        "  Result: PASS  passed=5  warned=1  failed=0  skipped=0  (elapsed: 84.1s)\n",
    ]
    for sample in benign_outputs:
        assert _runner._output_has_failure_summary(sample) is False, sample
        assert _runner._SOME_TESTS_FAILED_LINE_RE.search(sample) is None, sample

    # Real anchored failure summaries are still caught even alongside larger passing summaries.
    failing_outputs = [
        "=== 200 passed in 5.00s ===\n=== 1 failed, 18 passed in 1.00s ===\n",
        "Tests  1 failed | 826 passed (827)\n",
        "Failed!  - Failed:     1, Passed:    18, Skipped:     0, Total:    19\n",
        "  1 failed (12.3s)\n",
        "Result: PASS  passed=3  failed=1  skipped=0\n",
    ]
    for sample in failing_outputs:
        assert _runner._output_has_failure_summary(sample) is True, sample


def test_print_summary_wraps_long_failure_notes_within_bounded_table_width(capsys) -> None:
    """Long failure notes must wrap inside the Detail column instead of widening the table."""
    long_note = (
        "docker-unit: image=ijt_web_client:test, junit=pytest-unit.xml, "
        "in-image Python unit failed (System Tests / CI docker-smoke parity)"
    )
    results = [
        _runner.SuiteResult(
            name="web-client-docker-unit",
            ok=False,
            duration=154.3,
            counts="1 failed, 914 passed, 17 deselected",
            notes=[long_note],
        )
    ]
    rc = _runner._print_summary(results, total_time=154.3)
    out = _runner._strip_ansi(capsys.readouterr().out)
    assert rc == 1
    table_lines = [line for line in out.splitlines() if line.startswith("  ")]
    box_lines = [line for line in table_lines if line.strip().startswith(("┌", "│", "├", "└"))]
    assert box_lines
    widths = {len(line) for line in box_lines}
    assert len(widths) == 1, f"misaligned summary box widths: {widths}"
    assert next(iter(widths)) <= 160
    assert "docker-unit: image=ijt_web_client:test" in out
    assert "docker-smoke parity)" in out


def test_suite_root_python_tests_enforces_junit_contract(tmp_path, monkeypatch) -> None:
    """repo-static-root-tests must pass with valid JUnit and mark INCOMPLETE on missing XML."""
    monkeypatch.setattr(_runner, "ROOT", tmp_path)
    monkeypatch.setattr(_runner, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(_runner, "_ensure_server_smoke_requirements", lambda *_a, **_kw: True)
    (tmp_path / "tests").mkdir()

    def _fake_pass(cmd, **_kwargs):
        junit_arg = next(arg for arg in cmd if arg.startswith("--junitxml="))
        junit_path = Path(junit_arg.split("=", 1)[1])
        junit_path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<testsuite name="root" tests="3" failures="0" errors="0" skipped="1">\n'
            '  <testcase classname="t" name="a"/>\n'
            '  <testcase classname="t" name="b"/>\n'
            '  <testcase classname="t" name="c"><skipped/></testcase>\n'
            "</testsuite>\n",
            encoding="utf-8",
        )
        return 0, "2 passed, 1 skipped in 0.10s\n"

    monkeypatch.setattr(_runner, "_run_captured", _fake_pass)
    passed = _runner._suite_root_python_tests()
    assert passed.status is _runner.SuiteStatus.PASSED
    assert passed.counts == "2 passed, 1 skipped"

    monkeypatch.setattr(_runner, "_run_captured", lambda *_a, **_kw: (0, "0 tests ran\n"))
    incomplete = _runner._suite_root_python_tests()
    assert incomplete.status is _runner.SuiteStatus.INCOMPLETE
    assert any("JUnit XML report not found" in note for note in incomplete.notes)

    def _fake_fail(cmd, **_kwargs):
        junit_arg = next(arg for arg in cmd if arg.startswith("--junitxml="))
        junit_path = Path(junit_arg.split("=", 1)[1])
        junit_path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<testsuite name="root" tests="2" failures="1" errors="0" skipped="0">\n'
            '  <testcase classname="t" name="a"><failure message="boom"/></testcase>\n'
            '  <testcase classname="t" name="b"/>\n'
            "</testsuite>\n",
            encoding="utf-8",
        )
        return 1, "1 failed, 1 passed in 0.10s\n"

    monkeypatch.setattr(_runner, "_run_captured", _fake_fail)
    failed = _runner._suite_root_python_tests()
    assert failed.status is _runner.SuiteStatus.FAILED
    assert failed.counts == "1 failed, 1 passed"


def test_all_root_python_test_files_are_covered_by_runner_and_ci() -> None:
    """Every root tests/**/test_*.py file must be covered by both run_all_tests.py and ci.yml."""
    import inspect

    import yaml

    tests_root = _runner.REPO_ROOT / "tests"
    test_files = sorted(tests_root.rglob("test_*.py"))
    assert test_files, "expected repo-root test_*.py files under tests/"

    # 1. Root runner registers repo-static-root-tests in REPO_CHECKS / phase1_specs
    # and runs pytest over the entire tests/ directory without ignoring any files.
    spec = _runner.SUITE_REGISTRY.get("repo-static-root-tests")
    assert spec is not None
    assert spec.group is _runner.SuiteGroup.REPO_CHECKS
    assert "repo-static-root-tests" in _runner.phase1_specs()
    runner_src = inspect.getsource(spec.runner)
    assert '"pytest"' in runner_src and '"tests/"' in runner_src
    assert "--ignore" not in runner_src
    assert "verify_junit_report" in runner_src

    # 2. CI pre-commit job (required by all-required) runs pytest tests/ + verify_junit_report.py
    # without ignoring any root test_*.py files.
    ci_path = _runner.REPO_ROOT / ".github" / "workflows" / "ci.yml"
    ci_workflow = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    precommit_job = ci_workflow["jobs"]["pre-commit"]
    assert "pre-commit" in ci_workflow["jobs"]["all-required"]["needs"]
    root_test_steps = [
        step
        for step in precommit_job.get("steps", [])
        if isinstance(step.get("run"), str) and "pytest tests/" in step["run"]
    ]
    assert root_test_steps, "ci.yml pre-commit job must run `pytest tests/`"
    step_run = root_test_steps[0]["run"]
    assert "--junitxml=" in step_run
    assert "scripts/verify_junit_report.py" in step_run
    assert "--ignore" not in step_run

    # 3. Root pyproject.toml must not exclude any discovered tests/**/test_*.py file.
    pyproject_text = (_runner.REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for test_file in test_files:
        rel_posix = test_file.relative_to(_runner.REPO_ROOT).as_posix()
        assert f"--ignore={rel_posix}" not in pyproject_text
        assert f"--ignore {rel_posix}" not in pyproject_text
