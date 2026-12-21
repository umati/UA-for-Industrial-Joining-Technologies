#!/usr/bin/env python3
"""
run_all_tests.py — Canonical test orchestrator for IJT Test Client.

This is the ONE documented entry point for the IJT Test Client test suite.
It manages a virtual environment, runs static analysis (Phase 1), and executes
the full live specification_tests/ suite via pytest (Phase 2) — against either
the checked-in simulator (auto-launched) or a real Target Server described by a SUT manifest.

Both the simulator and a Target Server are "OPC UA Servers Under Test": they
run the exact same specification_tests/ suite. A SUT manifest
(--profile FILE.sut.yaml) only controls applicability (which conformance units apply),
safety (which state-changing methods/triggers are allowed), scoring, and
evidence reporting — it does not fork the test suite.

Usage:
  python run_all_tests.py                    # full run: Phase 1 + Phase 2 (simulator auto-launch)
  python run_all_tests.py --phase1           # static analysis only (no server)
  python run_all_tests.py --phase2           # specification_tests only (simulator auto-launch if no target)
  python run_all_tests.py --profile FILE.sut.yaml   # Phase 1 + strict preflight + specs + target evidence
  python run_all_tests.py --phase2 --profile FILE       # strict preflight + specs + target evidence only
  python run_all_tests.py --preflight-only --profile FILE  # configuration/readiness classification only
  python run_all_tests.py --endpoint opc.tcp://host:port    # ad hoc Target Server (no profile file needed)
  python run_all_tests.py --junit-xml=FILE   # write JUnit XML report
  python run_all_tests.py --excel=never      # disable Excel report generation
  python run_all_tests.py --no-auto-install-tools  # do not auto-install missing quality tools
  python run_all_tests.py --verbose          # verbose pytest output
  python run_all_tests.py --no-server-check  # skip pre-test server check
  python run_all_tests.py -- -k some_test    # simulator path only; target runs reject forwarded args
  python run_all_tests.py --help

Stable subcommands (recommended for regular use):
  python run_all_tests.py run --profile FILE.sut.yaml   # same as python run_all_tests.py --profile FILE
  python run_all_tests.py run --phase1                  # same as --phase1
  python run_all_tests.py inspect --endpoint URL        # read-only discovery + model inventory (no state change)
  python run_all_tests.py inspect --profile FILE        # same, endpoint taken from manifest
  python run_all_tests.py init-profile --endpoint URL --output FILE.sut.yaml  # guided manifest creation
  python run_all_tests.py refresh-profile --profile FILE.sut.yaml  # review current process IDs; confirm local save

Target Server options (used with --profile and/or --endpoint):
  --endpoint URL                    Endpoint override; suppresses simulator auto-launch
  --capabilities-file FILE          CU claim source override (a *.sut.yaml manifest)
  --tool-product-instance-uri PIU   Tool selection override
  --joining-process-id ID           JoiningProcess selection override
  --joining-process-origin-id ID    JoiningProcess origin override
  --mode {automated,guided}         Execution mode (default: automated)
  --scoring-mode {diagnostic,strict_profile,acceptance}
  --output-dir DIR                  Target evidence output directory override
  --interactive-prompts             Allow terminal prompts in --mode guided
  --skip-spec-tests                 Classification-only (no live specification_tests run)
  --spec-tests-timeout SECONDS      Live specification_tests subprocess timeout (default: 600)

Environment variables:
  OPCUA_SERVER_URL           Override server endpoint (default: opc.tcp://localhost:40462)
  OPCUA_SIMULATOR_EXE        Path to opcua_ijt_demo_application(.exe)
  OPCUA_STARTUP_TIMEOUT_SEC  Seconds to wait for simulator start (default: 30)
  OPCUA_CAPABILITIES_FILE    SUT manifest providing CU claims (see --capabilities-file precedence)
  SKIP_VENV_INSTALL          Set to "1" to skip pip install step (faster re-runs)
  IJT_RUNNER_NO_DELETE       Set to "1" to preserve runner outputs/tmp/caches

Precedence (resolved once per run; see helpers/runner_plan.py):
  Endpoint:      --endpoint > non-placeholder manifest endpoint > OPCUA_SERVER_URL > simulator auto-launch
                 (an already-running simulator on the default port is adopted, not ignored)
  CU claims:     --capabilities-file > the manifest itself > OPCUA_CAPABILITIES_FILE > simulator manifest
                 (a selected manifest that cannot be read fails the run; it never disables CU gating)

"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

# Suppress __pycache__ / .pyc generation for this process and all child processes.
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.dont_write_bytecode = True

for _parent in Path(__file__).resolve().parents:
    if (_parent / "scripts" / "tool_bootstrap.py").is_file():
        sys.path.insert(0, str(_parent / "scripts"))
        break
from runner_ownership import (
    ResourceInUse,
    claim_targets,
    environment_fingerprint,
    leased_python_command,
    resource_lock,
    target_identity,
    unique_directory,
)
from tool_bootstrap import ensure_uv, import_simulator_extract

if TYPE_CHECKING:
    from helpers.runner_plan import RunPlan

# Ensure stdout/stderr use UTF-8 on Windows (cp1252 can't encode box-drawing chars)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[3]

# ---------------------------------------------------------------------------
# Key paths
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent
_PYPROJECT = _HERE / "pyproject.toml"
_BANDIT_CONFIG = _REPO_ROOT / "pyproject.toml"
_IS_CI = bool(os.getenv("CI"))
_IS_DOCKER = os.getenv("IS_DOCKER") == "true"
_IS_GITHUB_ACTIONS = os.getenv("GITHUB_ACTIONS") == "true"
_ENV_IS_PRE_ISOLATED = _IS_DOCKER or _IS_GITHUB_ACTIONS


def _target_venv_dir() -> Path:
    if _IS_CI and not _ENV_IS_PRE_ISOLATED:
        return _HERE / ".venv_ci"
    return _HERE / ".venv_test"


# .venv_test is the normal test-runner venv.
# .venv_ci mirrors CI locally when the root runner passes CI=1 via --ci-mode.
# .venv is the runtime-only venv — kept separate so tests never alter the
# launch environment and vice versa.
VENV = _target_venv_dir()
_PYPROJECT = _HERE / "pyproject.toml"
_UV_LOCK = _HERE / "uv.lock"
REQUIREMENTS = _PYPROJECT  # backwards-compat alias

_RESULTS_DIR = _HERE / "test-results"
_DEFAULT_JUNIT = _RESULTS_DIR / "pytest-live.xml"
_DEFAULT_EXCEL_OUT = _RESULTS_DIR / "report.xlsx"
_TMP_DIR = _HERE / "tmp"
_SIMULATOR_MANIFEST = _HERE / "target_server_cu_profiles" / "simulator.sut.yaml"
_AUTO_INSTALL_TOOLS = False
_AUTO_INSTALL_BLOCKED_REASON: str | None = None
_RUN_START: float = 0.0  # set at main() entry; used to reject stale XML files
_RUNNER_SET_CAPABILITIES_FILE = False
_ISOLATED_RESULTS: Path | None = None
_ISOLATED_PLAN: RunPlan | None = None
_OWNERSHIP_DIR = _REPO_ROOT / ".state" / "runner-ownership"
_RUN_RETENTION_SECONDS = 24 * 60 * 60

# The OPC UA server port this client connects to.  Defined once here so every
# reference below derives from it — change the port in one place only.
_OPCUA_SERVER_PORT = 40462

_DEFAULT_SERVER_URL = f"opc.tcp://localhost:{_OPCUA_SERVER_PORT}"
_MIN_PYTHON = (3, 14)

# Well-known simulator binary locations relative to the repo root
_WELL_KNOWN_SIMULATOR_PATHS = [
    # Windows native binary (checked first on Windows)
    _REPO_ROOT / "OPC_UA_Servers" / "Release2" / "OPC_UA_IJT_Server_Simulator" / "opcua_ijt_demo_application.exe",
    # Linux / WSL binary
    _REPO_ROOT / "OPC_UA_Servers" / "Release2" / "OPC_UA_IJT_Server_Simulator_Linux" / "opcua_ijt_demo_application",
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _deletes_disabled() -> bool:
    """Return True when the runner must preserve existing files and directories."""
    return os.environ.get("IJT_RUNNER_NO_DELETE", "").strip().lower() in {"1", "true", "yes", "on"}


def _safe_rmtree(path: Path) -> None:
    """Remove a directory tree unless deletion is disabled for this run."""
    if _deletes_disabled():
        logger.info("[cleanup] Preserving directory because IJT_RUNNER_NO_DELETE=1: %s", path)
        return
    shutil.rmtree(path, ignore_errors=True)


def _safe_unlink(path: Path) -> None:
    """Remove a file unless deletion is disabled for this run."""
    if _deletes_disabled():
        logger.info("[cleanup] Preserving file because IJT_RUNNER_NO_DELETE=1: %s", path)
        return
    path.unlink(missing_ok=True)


def _prepare_results_dir() -> None:
    if not (_RESULTS_DIR / "runs").is_dir():
        _safe_rmtree(_RESULTS_DIR)
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)


def _venv_python(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")


def _venv_pip(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts" if os.name == "nt" else "bin") / ("pip.exe" if os.name == "nt" else "pip")


def _pip_constraint_args() -> list[str]:
    return []


def _pip_floor_args() -> list[str]:
    return []


def _is_port_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _parse_opcua_endpoint(url: str) -> tuple[str, int]:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return parsed.hostname or "localhost", parsed.port or _OPCUA_SERVER_PORT


def _prepare_tmp_dir() -> None:
    """Reset runner-managed tmp workspace and recreate tmp/pytest/."""
    _TMP_DIR.mkdir(parents=True, exist_ok=True)
    if _deletes_disabled():
        (_TMP_DIR / "pytest").mkdir(parents=True, exist_ok=True)
        return
    for child in _TMP_DIR.iterdir():
        name = child.name
        managed = name in {
            "pytest",
            "pytest_tmp",
            "pip-audit-cache",
            "pip-cache",
            "ruff-cache",
        } or name.startswith("server_instance_")
        if not managed:
            continue
        with contextlib.suppress(OSError):
            if child.is_dir():
                _safe_rmtree(child)
            else:
                _safe_unlink(child)
    sc_root = _sourcecontrol_root()
    if sc_root.exists() and sc_root != _TMP_DIR:
        for child in sc_root.iterdir():
            if child.name.startswith("_ijt_sim_") and child.is_dir():
                with contextlib.suppress(OSError):
                    _safe_rmtree(child)
    pytest_tmp = _TMP_DIR / "pytest"
    pytest_tmp.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Logging / output helpers
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("run_all_tests")
logging.getLogger("asyncua").setLevel(logging.ERROR)

_USE_COLOUR: bool = False
_VERBOSE: bool = False

_ANSI_GREEN = "\033[92m"
_ANSI_RED = "\033[91m"
_ANSI_YELLOW = "\033[93m"
_ANSI_CYAN = "\033[96m\033[1m"
_ANSI_RESET = "\033[0m"


def _enable_ansi_windows() -> bool:
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
            return True
        return False
    except Exception:
        return False


def _c(ansi: str, text: str) -> str:
    return f"{ansi}{text}{_ANSI_RESET}" if _USE_COLOUR else text


def _log(msg: str) -> None:
    """Write *msg* to stdout immediately."""
    sys.stdout.write(msg + "\n")
    sys.stdout.flush()


def _log_verbose(msg: str) -> None:
    """Emit noisy diagnostic output only when verbose mode is enabled."""
    if _VERBOSE and msg.strip():
        _log(msg)


def _banner(title: str) -> None:
    width = 50
    bar = "═" * width
    pad = title.ljust(width - 2)
    _log("")
    _log(_c(_ANSI_CYAN, f"╔{bar}╗"))
    _log(_c(_ANSI_CYAN, f"║  {pad}║"))
    _log(_c(_ANSI_CYAN, f"╚{bar}╝"))


def _divider() -> None:
    _log(_c(_ANSI_CYAN, "─" * 52))


def _section(title: str) -> None:
    _log(_c(_ANSI_CYAN, f"\n  ── {title} ──"))


# ---------------------------------------------------------------------------
# Result helper
# ---------------------------------------------------------------------------


class _StepResult:
    """Result of a single test / analysis step."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.ok: bool = False
        self.skipped: bool = False
        self.warn: bool = False  # advisory: ran with issues but does not block the suite
        self.incomplete: bool = False
        self.note: str = ""
        self.duration: float = 0.0

    def print_line(self) -> None:
        width = 44
        dots = "." * max(0, width - len(self.label))
        if self.skipped:
            status = _c(_ANSI_YELLOW, "SKIP")
        elif self.incomplete:
            status = _c(_ANSI_YELLOW, "INCOMPLETE")
        elif self.warn:
            status = _c(_ANSI_YELLOW, "WARN")
        elif self.ok:
            status = _c(_ANSI_GREEN, "PASS")
        else:
            status = _c(_ANSI_RED, "FAIL")
        suffix = f"  ({self.note})" if self.note else ""
        _log(f"  {self.label} {dots} {status} ({self.duration:.1f}s){suffix}")


def _summarize_results(results: list[_StepResult]) -> tuple[dict[str, int], str, int]:
    """Count runner-step outcomes and resolve failure/incomplete exit precedence."""
    passed = sum(1 for r in results if r.ok and not r.skipped and not r.warn and not r.incomplete)
    warned = sum(1 for r in results if r.warn and not r.skipped and not r.incomplete)
    failed = sum(1 for r in results if not r.ok and not r.skipped and not r.warn and not r.incomplete)
    skipped = sum(1 for r in results if r.skipped)
    incomplete = sum(1 for r in results if r.incomplete and not r.skipped)
    counts = {
        "passed": passed,
        "warned": warned,
        "failed": failed,
        "skipped": skipped,
        "incomplete": incomplete,
    }

    if failed:
        return counts, "FAIL", 1
    if incomplete:
        from helpers.cu_coverage_report import INCOMPLETE_EXIT_CODE

        return counts, "INCOMPLETE", INCOMPLETE_EXIT_CODE
    return counts, "PASS", 0


# ---------------------------------------------------------------------------
# Subprocess runner
# ---------------------------------------------------------------------------


def _kill_proc_tree(pid: int) -> None:
    """Kill *pid* and all its descendants.

    On Windows, ``taskkill /F /T`` also forces child processes to release
    inherited pipe handles — preventing the communicate() deadlock where
    grandchild processes (e.g. semgrep workers) keep stdout/stderr pipes open
    after their parent has been killed.
    On Unix, SIGKILL is sent to the whole process group.
    """
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        import signal

        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            try:
                pgid = os.getpgid(pid)
                if hasattr(os, "getpgrp") and pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGKILL)


def _run(
    cmd: list[str],
    *,
    cwd: Path = _HERE,
    extra_env: dict[str, str] | None = None,
    timeout: int | None = 300,
    timeout_label: str | None = None,
) -> tuple[int, str]:
    """
    Run *cmd* and return (returncode, combined_stdout_stderr).
    Never raises — errors are captured and returned via returncode.

    Uses Popen + communicate(timeout) so that on TimeoutExpired we can kill
    the entire process tree before draining pipes.  This avoids the Windows
    deadlock where grandchild processes (e.g. semgrep parallel workers) keep
    inherited pipe handles open after the parent exits, causing communicate()
    to block indefinitely.

    Default timeout is 300s — prevents network tools (pip_audit, semgrep) from
    hanging indefinitely on SSL/network issues.
    """
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    cmd = leased_python_command(cmd, env.get("IJT_RUN_LEASES"))
    try:
        with subprocess.Popen(
            [str(c) for c in cmd],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        ) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
                return proc.returncode, (stdout or "") + (stderr or "")
            except subprocess.TimeoutExpired:
                _kill_proc_tree(proc.pid)
                proc.kill()
                try:
                    stdout, stderr = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    stdout, stderr = "", ""
                label = timeout_label or cmd[0]
                return 1, f"[TIMEOUT] Command exceeded {timeout}s limit: {label}\n"
    except FileNotFoundError:
        return 1, f"[ERROR] Command not found: {cmd[0]}\n"
    except Exception as exc:
        return 1, f"[ERROR] Unexpected error: {exc}\n"


# ---------------------------------------------------------------------------
# Tool availability helpers
# ---------------------------------------------------------------------------


def _tool_available(module_name: str) -> bool:
    """Return True if *module_name* can be imported by the current interpreter."""
    result = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        check=False,
        capture_output=True,
    )
    return result.returncode == 0


def _binary_available(name: str) -> bool:
    """Return True if *name* is found on PATH."""
    return shutil.which(name) is not None


def _default_auto_install_tools() -> bool:
    """Best-practice default: auto-install locally, keep CI reproducible."""
    return not bool(os.environ.get("CI"))


def _ensure_python_tool(*, module_name: str, pip_package: str, label: str) -> tuple[bool, str]:
    """Ensure a Python module tool is available, optionally auto-installing it."""
    if _tool_available(module_name):
        return True, ""
    if not _AUTO_INSTALL_TOOLS:
        return False, f"not installed  (pip install {pip_package})"
    global _AUTO_INSTALL_BLOCKED_REASON
    if _AUTO_INSTALL_BLOCKED_REASON:
        return False, _AUTO_INSTALL_BLOCKED_REASON

    _log(f"  [setup] Installing missing tool: {label} ({pip_package}) ...")
    rc, output = _run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            *_pip_floor_args(),
            pip_package,
        ],
        timeout=300,
    )
    if rc == 0 and _tool_available(module_name):
        return True, "auto-installed"
    network_error_markers = (
        "Failed to establish a new connection",
        "Max retries exceeded",
        "NameResolutionError",
        "Temporary failure in name resolution",
    )
    if any(marker in output for marker in network_error_markers):
        _AUTO_INSTALL_BLOCKED_REASON = "auto-install unavailable (network/index access blocked)"
    if output.strip():
        _log(output)
    return False, f"auto-install failed for {pip_package}"


def _ensure_cli_tool(
    *, binary_name: str, pip_package: str, label: str, module_name: str | None = None
) -> tuple[bool, str]:
    """Ensure a CLI tool is available, optionally auto-installing it."""
    if _binary_available(binary_name) or (module_name and _tool_available(module_name)):
        return True, ""
    if not _AUTO_INSTALL_TOOLS:
        return False, f"Install: pip install {pip_package}"
    global _AUTO_INSTALL_BLOCKED_REASON
    if _AUTO_INSTALL_BLOCKED_REASON:
        return False, _AUTO_INSTALL_BLOCKED_REASON

    _log(f"  [setup] Installing missing tool: {label} ({pip_package}) ...")
    rc, output = _run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            *_pip_floor_args(),
            pip_package,
        ],
        timeout=300,
    )
    has_tool = _binary_available(binary_name) or (module_name and _tool_available(module_name))
    if rc == 0 and has_tool:
        return True, "auto-installed"
    network_error_markers = (
        "Failed to establish a new connection",
        "Max retries exceeded",
        "NameResolutionError",
        "Temporary failure in name resolution",
    )
    if any(marker in output for marker in network_error_markers):
        _AUTO_INSTALL_BLOCKED_REASON = "auto-install unavailable (network/index access blocked)"
    if output.strip():
        _log(output)
    return False, f"auto-install failed for {pip_package}"


def _ensure_precommit_hooks() -> None:
    """Install pre-commit hooks into .git/hooks/ if not already present (best-effort)."""
    if not shutil.which("git"):
        return
    git_root = _HERE
    # Walk up to find .git directory (project may be nested in a monorepo)
    for parent in [_HERE] + list(_HERE.parents):
        if (parent / ".git").exists():
            git_root = parent
            break
    hook_path = git_root / ".git" / "hooks" / "pre-commit"
    if hook_path.exists():
        return  # already installed
    if not _tool_available("pre_commit"):
        return  # pre-commit not installed — skip silently
    logger.info("Installing pre-commit hooks …")
    try:
        subprocess.run(
            [str(_venv_python(VENV)), "-m", "pre_commit", "install", "--install-hooks"],
            cwd=str(git_root),
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("pre-commit hook setup skipped (%s)", exc)


# ---------------------------------------------------------------------------
# Venv management
# ---------------------------------------------------------------------------

# Legacy venv directory names predating the .venv / .venv_test / .venv_ci convention.
_STALE_VENV_NAMES: tuple[str, ...] = ("venv", "venv_test", "env", "ENV", ".venv_backup")


def _remove_stale_venvs() -> None:
    """Delete obsolete virtual-environment directories from the project root.

    Canonical dirs (``.venv`` runtime, ``.venv_test`` tests, and ``.venv_ci``
    local CI-mode) are never touched.
    Legacy aliases (for example ``.venv_wsl``) are also preserved.
    Everything in :data:`_STALE_VENV_NAMES` is removed so that users who pull
    fresh code start from a known-clean state.
    """
    for name in _STALE_VENV_NAMES:
        stale = _HERE / name
        if stale.is_dir():
            logger.info("[cleanup] Stale virtual environment found: %s", stale)
            _safe_rmtree(stale)


def _sync_environment(venv_dir: Path = VENV) -> None:
    """Synchronize or verify virtual environment dependencies using uv."""
    uv = ensure_uv(_HERE)
    env = os.environ.copy()
    env["UV_PROJECT_ENVIRONMENT"] = str(venv_dir.resolve())
    if os.environ.get("SKIP_VENV_INSTALL") == "1":
        logger.info("Verifying uv environment (SKIP_VENV_INSTALL=1)")
        try:
            subprocess.check_call(
                [uv, "sync", "--check", "--locked", "--group", "dev"],
                cwd=str(_HERE),
                env=env,
            )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                "The existing test environment is not synchronized with pyproject.toml/uv.lock. "
                "Unset SKIP_VENV_INSTALL and rerun."
            ) from exc
        return
    logger.info("Synchronizing %s with uv (group dev)...", venv_dir.name)
    subprocess.check_call(
        [uv, "sync", "--locked", "--group", "dev"],
        cwd=str(_HERE),
        env=env,
    )


def ensure_venv() -> None:
    """Ensure the virtual environment is prepared and up-to-date."""
    _remove_stale_venvs()
    _sync_environment(VENV)


def install_requirements() -> None:
    """Synchronize dependencies using uv."""
    _sync_environment(VENV)


def _relaunch_if_needed() -> None:
    """Re-exec this script under the venv Python if not already running inside it."""
    venv_py = _venv_python(VENV)
    if not venv_py.exists():
        return
    try:
        current = Path(sys.prefix).resolve()
        target = VENV.resolve()
        if current == target:
            return
    except Exception:
        return
    # Tell the re-launched process to skip install (already done above)
    env = os.environ.copy()
    env["SKIP_VENV_INSTALL"] = "1"
    # Popen() + sys.exit() instead of os.execve():
    # On Windows, os.execve uses P_OVERLAY (CreateProcess + ExitProcess), creating a
    # grandchild that inherits stdout/stderr pipe write-handles. Any parent using
    # Popen(stdout=PIPE).communicate() then blocks forever because the grandchild
    # keeps those handles open. Waiting for the child keeps pipe handles ordered and
    # lets it flush reports after Ctrl+C before the launcher exits.
    script_path = str(Path(__file__).resolve())
    process = subprocess.Popen([str(venv_py), script_path, *sys.argv[1:]], env=env, cwd=str(_HERE))
    try:
        return_code = process.wait()
    except KeyboardInterrupt:
        logger.warning("Ctrl+C received during venv relaunch. Waiting up to 30s for the runner to finish.")
        try:
            return_code = process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            logger.error("The relaunched runner did not finish. Terminating its process tree.")
            _kill_proc_tree(process.pid)
            try:
                return_code = process.wait(timeout=5)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                return_code = 2
        except KeyboardInterrupt:
            logger.warning("A second Ctrl+C forced termination of the relaunched runner.")
            _kill_proc_tree(process.pid)
            try:
                return_code = process.wait(timeout=5)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                return_code = 2
        if return_code == 0:
            return_code = 2
    sys.exit(return_code)


# ---------------------------------------------------------------------------
# Server helpers
# ---------------------------------------------------------------------------


def _get_server_url() -> str:
    return os.environ.get("OPCUA_SERVER_URL", _DEFAULT_SERVER_URL)


def _parse_server_url() -> tuple[str, int]:
    """Parse OPCUA_SERVER_URL and return (host, port)."""
    return _parse_opcua_endpoint(_get_server_url())


def _startup_timeout_s() -> float:
    """Return simulator startup timeout in seconds."""
    try:
        return float(os.environ.get("OPCUA_STARTUP_TIMEOUT_SEC", "30"))
    except ValueError:
        return 30.0


def _is_opcua_ready(url: str, timeout_s: float) -> bool:
    """Return True when the endpoint accepts a real OPC UA connection."""
    try:
        from helpers.server_manager import wait_for_opcua_ready

        return wait_for_opcua_ready(url, timeout_s=timeout_s)
    except Exception as exc:  # noqa: BLE001
        logger.debug("OPC UA readiness probe failed: %s", exc)
        return False


_server_tmp_dir: Path | None = None  # set by _launch_simulator_on_port; cleared in finally


def _sourcecontrol_root() -> Path:
    """Return the SourceControl root when this checkout is below it."""
    for parent in [_HERE, *_HERE.parents]:
        if parent.name.lower() == "sourcecontrol":
            return parent
    return _TMP_DIR


def _simulator_tmp_dir(port: int) -> Path:
    """Return a short runner-managed simulator copy path for Windows MAX_PATH safety."""
    suffix = f"_ijt_sim_{port}"
    if _deletes_disabled():
        suffix = f"{suffix}_{os.getpid()}_{int(time.time())}"
    return _sourcecontrol_root() / suffix


def _adopt_simulator_endpoint(server_url: str) -> None:
    """Publish *server_url* (and the simulator manifest) as this run's endpoint.

    Called for both an auto-launched simulator and one that was already
    listening, so the resolved endpoint always reaches the frozen run plan and
    the pytest child processes instead of being left unset.
    """
    global _RUNNER_SET_CAPABILITIES_FILE

    os.environ["OPCUA_SERVER_URL"] = server_url
    if "OPCUA_CAPABILITIES_FILE" not in os.environ and _SIMULATOR_MANIFEST.exists():
        os.environ["OPCUA_CAPABILITIES_FILE"] = str(_SIMULATOR_MANIFEST)
        _RUNNER_SET_CAPABILITIES_FILE = True
        _log(f"  [server] Using simulator SUT manifest: {_SIMULATOR_MANIFEST.name}")


def _launch_simulator_on_port(port: int, exe: str) -> subprocess.Popen | None:
    """Copy the binary dir to a temp location, patch the port config, and launch.

    Stores the temp dir in the module-global ``_server_tmp_dir`` so the caller's
    finally block can remove it via ``shutil.rmtree(_server_tmp_dir, ignore_errors=True)``.
    Returns the Popen handle on success, None on failure (temp dir cleaned on failure).
    """
    global _server_tmp_dir

    exe_path = Path(exe)
    if not exe_path.exists():
        _log(f"  [server] Binary not found: {exe}")
        return None

    src_dir = exe_path.parent
    tmp_dir = _simulator_tmp_dir(port)
    _log(f"  [server] Launching simulator on port {port} (copied to {tmp_dir})")
    try:
        if tmp_dir.exists():
            _safe_rmtree(tmp_dir)
        shutil.copytree(src_dir, tmp_dir)
    except OSError as exc:
        _log(f"  [server] Failed to copy binary dir: {exc}")
        _safe_rmtree(tmp_dir)
        return None

    cfg_path = tmp_dir / "server_configuration.json"
    if cfg_path.exists():
        try:
            with cfg_path.open(encoding="utf-8") as fh:
                cfg = json.load(fh)
            cfg.setdefault("serverConfigurationData", {})["serverEndpointTCPPort"] = port
            with cfg_path.open("w", encoding="utf-8") as fh:
                json.dump(cfg, fh, indent=2)
        except (OSError, ValueError) as exc:
            _log(f"  [server] Failed to patch server_configuration.json: {exc}")
            _safe_rmtree(tmp_dir)
            return None

    try:
        proc = subprocess.Popen(
            [str(tmp_dir / exe_path.name)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(tmp_dir),
        )
    except OSError as exc:
        _log(f"  [server] Failed to launch binary: {exc}")
        _safe_rmtree(tmp_dir)
        return None

    server_url = f"opc.tcp://localhost:{port}"
    if _is_opcua_ready(server_url, timeout_s=_startup_timeout_s()):
        _log(f"  [server] Ready on port {port}")
        _adopt_simulator_endpoint(server_url)
        _server_tmp_dir = tmp_dir
        return proc

    _log("  [server] Timed out waiting for simulator — terminating")
    proc.terminate()
    _safe_rmtree(tmp_dir)
    return None


def _ensure_server(port: int = _OPCUA_SERVER_PORT) -> subprocess.Popen | None:
    """Start OPC UA server if not already running. Returns Popen handle or None.

    If OPCUA_SERVER_URL is already set the caller manages the server — skip auto-launch.
    If a simulator is already listening on *port*, or one is launched here,
    ``os.environ["OPCUA_SERVER_URL"]`` is set to that endpoint so the run plan and
    every live test can locate it. Returning None therefore does not mean
    "no endpoint": it only means this runner does not own the server process.
    """
    if os.environ.get("OPCUA_SERVER_URL"):
        _log("  [server] OPCUA_SERVER_URL already set — skipping auto-launch")
        return None
    if _is_port_reachable("localhost", port):
        server_url = f"opc.tcp://localhost:{port}"
        if _is_opcua_ready(server_url, timeout_s=min(_startup_timeout_s(), 10.0)):
            _log(f"  [server] Already running on port {port}")
            # Adopt the reachable simulator as this run's endpoint; without this
            # the frozen plan would keep an empty endpoint and skip live tests.
            _adopt_simulator_endpoint(server_url)
        else:
            _log(f"  [server] Port {port} is open but OPC UA handshake failed")
        return None
    exe = os.environ.get("OPCUA_SIMULATOR_EXE")
    if not exe:
        extract = import_simulator_extract(_REPO_ROOT / "scripts")
        if extract is None:
            _log(
                "  [server] Shared simulator_extract unavailable (scripts/simulator_extract.py absent); "
                "set OPCUA_SIMULATOR_EXE or use a full IJT clone for auto-extract"
            )
        else:
            ready = extract.ensure_present_simulator_packages(extract.default_server_dir(_REPO_ROOT))
            if not ready:
                _log("  [server] No simulator package prepared from present ZIPs")
        for candidate in _WELL_KNOWN_SIMULATOR_PATHS:
            if candidate.exists():
                exe = str(candidate)
                break
    if not exe:
        _log("  [server] No simulator binary found — Phase 2 will be skipped")
        _log("  [server] Set OPCUA_SIMULATOR_EXE=<path> to enable auto-launch")
        return None
    return _launch_simulator_on_port(port, exe)


def _check_server(skip: bool) -> None:
    """Print informational pre-test server status messages."""
    if skip:
        return
    host, port = _parse_server_url()
    url = _get_server_url()
    logger.info("Checking OPC UA server at %s ...", url)
    if _is_port_reachable(host, port):
        if _is_opcua_ready(url, timeout_s=min(_startup_timeout_s(), 10.0)):
            logger.info("OK Server is reachable - tests will connect normally.")
        else:
            logger.warning("NO Server TCP port is open but OPC UA handshake failed.")
        return
    sim_exe = os.environ.get("OPCUA_SIMULATOR_EXE")
    well_known = None
    if not sim_exe:
        well_known = next((p for p in _WELL_KNOWN_SIMULATOR_PATHS if p.exists()), None)
    if sim_exe or well_known:
        logger.info("No existing OPC UA server reachable at %s:%s; auto-launch will run.", host, port)
    else:
        logger.warning("No OPC UA server reachable at %s:%s", host, port)
    if sim_exe:
        logger.info("  Auto-launch enabled: OPCUA_SIMULATOR_EXE=%s", sim_exe)
    else:
        if well_known:
            logger.info("  Simulator found at well-known path: %s", well_known)
            logger.info("  Will attempt to start it automatically.")
        else:
            logger.info("  No simulator found. To auto-launch, set:")
            logger.info("    OPCUA_SIMULATOR_EXE=<path/to/opcua_ijt_demo_application>")
    timeout = os.environ.get("OPCUA_STARTUP_TIMEOUT_SEC", "30")
    logger.info("  Startup timeout: %ss (OPCUA_STARTUP_TIMEOUT_SEC)", timeout)
    logger.info("  Live tests will be skipped if the server cannot be reached.")


def _print_test_count(pytest_args: list[str] | None = None) -> None:
    """Run pytest --collect-only and print a summary of found tests."""
    try:
        result = subprocess.run(
            [
                str(_venv_python(VENV)),
                "-m",
                "pytest",
                *(pytest_args or []),
                "--collect-only",
                "-q",
                "--tb=no",
            ],
            cwd=_HERE,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        for line in reversed(result.stdout.splitlines()):
            line = line.strip()
            if line and ("test" in line or "item" in line or "warning" in line or "error" in line):
                logger.info("Test suite: %s", line)
                break
    except Exception:
        pass  # non-critical


# ---------------------------------------------------------------------------
# Sanity checks (always run, before Phase 1)
# ---------------------------------------------------------------------------


def _sanity_checks() -> list[_StepResult]:
    """Return results for basic environment sanity checks."""
    results: list[_StepResult] = []

    r = _StepResult("[SANITY] Python >= 3.14")
    t0 = time.monotonic()
    r.ok = sys.version_info >= _MIN_PYTHON
    r.note = (
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        if r.ok
        else f"got {sys.version_info.major}.{sys.version_info.minor} — upgrade recommended"
    )
    r.duration = time.monotonic() - t0
    results.append(r)

    r2 = _StepResult("[SANITY] uv.lock")
    t0 = time.monotonic()
    r2.ok = _UV_LOCK.exists()
    r2.note = "" if r2.ok else "file not found"
    r2.duration = time.monotonic() - t0
    results.append(r2)

    r3 = _StepResult("[SANITY] pyproject.toml")
    t0 = time.monotonic()
    r3.ok = _PYPROJECT.exists()
    r3.note = "" if r3.ok else "file not found"
    r3.duration = time.monotonic() - t0
    results.append(r3)

    r4 = _StepResult("[SANITY] test-results/ dir")
    t0 = time.monotonic()
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    r4.ok = _RESULTS_DIR.is_dir()
    r4.duration = time.monotonic() - t0
    results.append(r4)

    return results


# ---------------------------------------------------------------------------
# Phase 1 steps — static / quality analysis + unit tests
# ---------------------------------------------------------------------------


def _step_ruff_lint() -> _StepResult:
    """Run ruff linter; write JSON report to test-results/ruff.json."""
    result = _StepResult("[PHASE 1] ruff lint")
    t0 = time.monotonic()
    ok, note = _ensure_python_tool(module_name="ruff", pip_package="ruff", label="ruff")
    if not ok:
        result.skipped = True
        result.note = note
        result.duration = time.monotonic() - t0
        return result
    rc, output = _run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            ".",
            "--output-format=json",
            "--cache-dir",
            str(_TMP_DIR / "ruff-cache"),
        ]
    )
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    (_RESULTS_DIR / "ruff.json").write_text(output, encoding="utf-8")
    if not result.ok:
        _log(output)
    return result


def _step_ruff_format() -> _StepResult:
    result = _StepResult("[PHASE 1] ruff format check")
    t0 = time.monotonic()
    ok, note = _ensure_python_tool(module_name="ruff", pip_package="ruff", label="ruff")
    if not ok:
        result.skipped = True
        result.note = note
        result.duration = time.monotonic() - t0
        return result
    rc, output = _run(
        [
            sys.executable,
            "-m",
            "ruff",
            "format",
            "--check",
            ".",
            "--cache-dir",
            str(_TMP_DIR / "ruff-cache"),
        ]
    )
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    if rc != 0:
        result.note = "style diffs found — run: ruff format ."
        _log(output)
    return result


def _step_mypy() -> _StepResult:
    """Run mypy with the same strict command CI uses for Test Client."""
    result = _StepResult("[PHASE 1] mypy")
    t0 = time.monotonic()
    ok, note = _ensure_python_tool(module_name="mypy", pip_package="mypy", label="mypy")
    if not ok:
        result.skipped = True
        result.note = note
        result.duration = time.monotonic() - t0
        return result
    rc, output = _run([sys.executable, "-m", "mypy", ".", "--ignore-missing-imports", "--no-error-summary"])
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    (_RESULTS_DIR / "mypy.txt").write_text(output, encoding="utf-8")
    if not result.ok:
        result.note = "mypy exited with code %d — see test-results/mypy.txt" % rc
        _log(output)
    return result


def _step_bandit() -> _StepResult:
    """Run bandit security linter; write JSON report to test-results/bandit.json."""
    result = _StepResult("[PHASE 1] bandit")
    t0 = time.monotonic()
    ok, note = _ensure_python_tool(module_name="bandit", pip_package="bandit", label="bandit")
    if not ok:
        result.skipped = True
        result.note = note
        result.duration = time.monotonic() - t0
        return result
    cmd: list[str] = [
        sys.executable,
        "-m",
        "bandit",
        "-r",
        ".",
        "--severity-level",
        "medium",
        "-f",
        "json",
    ]
    if _BANDIT_CONFIG.exists():
        cmd += ["-c", str(_BANDIT_CONFIG)]
    rc, output = _run(cmd)
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    (_RESULTS_DIR / "bandit.json").write_text(output, encoding="utf-8")
    for line in output.splitlines():
        if line.strip().startswith("Total issues"):
            result.note = line.strip()
            break
    if not result.ok:
        _log(output)
    return result


def _is_https_reachable(host: str, timeout: float = 5.0) -> bool:
    """Fast preflight: return True only if a verified HTTPS connection to host succeeds.

    Prefer requests when available because Semgrep and pip-audit use the
    requests/certifi trust path. Returns False immediately on SSL cert errors,
    connection refused, or timeout, avoiding the multi-minute retry delays that
    advisory tools impose on failure.
    """
    path = {
        "pypi.org": "/pypi/pip/json",
        "semgrep.dev": "/c/p/default",
    }.get(host, "/")
    url = f"https://{host}{path}"
    try:
        try:
            import requests  # type: ignore[import-untyped]
        except Exception:
            import urllib.request

            # safe: always https; host is a known constant (pypi.org, semgrep.dev)
            urllib.request.urlopen(url, timeout=timeout)  # noqa: S310  # nosec B310
        else:
            response = requests.get(url, timeout=timeout)
            response.raise_for_status()
        return True
    except Exception:
        return False


def _step_pip_audit() -> _StepResult:
    """Run pip-audit CVE scanner; write JSON report to test-results/pip-audit.json."""
    result = _StepResult("[PHASE 1] pip-audit")
    t0 = time.monotonic()
    ok, note = _ensure_python_tool(module_name="pip_audit", pip_package="pip-audit", label="pip-audit")
    if not ok:
        result.skipped = True
        result.note = note
        result.duration = time.monotonic() - t0
        return result
    if not _is_https_reachable("pypi.org"):
        result.ok = True
        result.skipped = True
        result.note = "network/TLS unavailable — pip-audit skipped"
        result.duration = time.monotonic() - t0
        return result
    pip_audit_cache = _TMP_DIR / "pip-audit-cache"
    pip_audit_cache.mkdir(parents=True, exist_ok=True)
    rc, output = _run(
        [
            sys.executable,
            "-m",
            "pip_audit",
            "--format",
            "json",
            "--progress-spinner",
            "off",
            "--timeout",
            "5",
            "--cache-dir",
            str(pip_audit_cache),
        ],
        extra_env={
            # Keep cache local to project temp dir to avoid user-profile permission issues.
            "PIP_AUDIT_CACHE_DIR": str(pip_audit_cache),
            "PIP_CACHE_DIR": str(pip_audit_cache),
        },
        timeout=90 if os.environ.get("CI") else 30,
        timeout_label="pip-audit",
    )
    result.duration = time.monotonic() - t0
    (_RESULTS_DIR / "pip-audit.json").write_text(output, encoding="utf-8")
    try:
        # pip-audit writes JSON to stdout and progress text to stderr; _run()
        # merges both — extract the JSON blob by finding the outermost { }.
        json_start = output.find("{")
        json_end = output.rfind("}") + 1
        json_text = output[json_start:json_end] if json_start >= 0 else output
        data = json.loads(json_text)
        vulns = [v for dep in data.get("dependencies", []) for v in dep.get("vulns", [])]
        fixable = [v for v in vulns if v.get("fix_versions")]
        if fixable:
            result.ok = False
            result.note = f"{len(fixable)} fixable CVE(s) — see test-results/pip-audit.json"
            _log(output)
        elif vulns:
            result.ok = True
            result.note = f"{len(vulns)} advisory CVE(s), none fixable — see pip-audit.json"
        else:
            result.ok = True
            result.note = "0 vulnerabilities"
    except Exception:
        # When pip-audit cannot reach PyPI (offline/corporate firewall), do not fail the full
        # test run as "CVEs found" — treat it as a skipped network-dependent check.
        network_error_markers = (
            "Failed to establish a new connection",
            "Max retries exceeded",
            "ConnectionError",
            "CERTIFICATE_VERIFY_FAILED",
            "NameResolutionError",
            "Temporary failure in name resolution",
            "socket operation was attempted to an unreachable network",
            "[TIMEOUT]",
        )
        if any(marker in output for marker in network_error_markers):
            result.ok = True
            result.skipped = True
            result.note = "network unavailable for pip-audit (security check skipped)"
            return result
        result.ok = rc == 0
        if not result.ok:
            result.note = "pip-audit failed — see test-results/pip-audit.json"
            _log(output)
    return result


def _step_detect_secrets() -> _StepResult:
    """Scan for leaked secrets with detect-secrets; skip if not installed."""
    result = _StepResult("[PHASE 1] detect-secrets")
    t0 = time.monotonic()
    ok, note = _ensure_cli_tool(
        binary_name="detect-secrets",
        module_name="detect_secrets",
        pip_package="detect-secrets",
        label="detect-secrets",
    )
    if not ok:
        result.skipped = True
        result.note = note
        result.duration = time.monotonic() - t0
        return result
    has_bin = _binary_available("detect-secrets")
    cmd = ["detect-secrets", "scan", "."] if has_bin else [sys.executable, "-m", "detect_secrets", "scan", "."]
    baseline = _HERE / ".secrets.baseline"
    if baseline.exists():
        cmd += ["--baseline", str(baseline)]
    rc, output = _run(cmd)
    result.duration = time.monotonic() - t0
    if rc != 0 and "PermissionError: [WinError 5]" in output:
        result.skipped = True
        result.ok = True
        result.note = "detect-secrets scan blocked by Windows policy (WinError 5); non-actionable on this host"
        return result
    try:
        data = json.loads(output)
        secret_count = sum(len(v) for v in data.get("results", {}).values())
        result.ok = secret_count == 0
        if secret_count:
            result.note = f"{secret_count} potential secret(s) — review .secrets.baseline"
    except (json.JSONDecodeError, AttributeError):
        result.ok = rc == 0
    if not result.ok:
        _log(output)
    return result


def _step_unit_tests() -> _StepResult:
    """Run pytest over tests/unit/ if it exists; skipped otherwise."""
    result = _StepResult("[PHASE 1] pytest unit")
    t0 = time.monotonic()
    unit_dir = _HERE / "tests" / "unit"
    if not unit_dir.exists():
        result.skipped = True
        result.note = "no tests/unit/ directory"
        result.duration = time.monotonic() - t0
        return result
    unit_xml = str(_RESULTS_DIR / "pytest-unit.xml")
    pytest_args: list[str] = [
        str(unit_dir),
        "-q",
        "--tb=short",
        f"--junitxml={unit_xml}",
    ]
    if _tool_available("pytest_cov"):
        pytest_args += [
            # Cover only helpers/ — the library actually tested by unit tests.
            # Using --cov=. would include live/specification tests files (0% coverage)
            # and pull the total far below the fail_under threshold.
            "--cov=helpers",
            f"--cov-report=xml:{_RESULTS_DIR / 'coverage.xml'}",
            f"--cov-report=html:{_RESULTS_DIR / 'htmlcov'}",
            "--cov-report=term-missing",
            # fail_under threshold is in [tool.coverage.report] in pyproject.toml
        ]
    cmd: list[str] = [sys.executable, "-m", "pytest", *pytest_args]
    rc, output = _run(
        cmd,
        extra_env={"IJT_CU_COVERAGE_REPORT_FILE": str(_RESULTS_DIR / "cu-coverage-report-unit.json")},
        timeout=600,
        timeout_label="pytest unit",
    )
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if "passed" in stripped or "failed" in stripped or "error" in stripped:
            result.note = stripped.strip("= ").strip() + _pytest_total_coverage(output)
            break
    if not result.ok:
        _log(output)
    return result


def _pytest_total_coverage(output: str) -> str:
    """Return "; coverage N%" from pytest-cov's fail-under line, or "" when absent."""
    matches = re.findall(r"\bTotal coverage:\s*(\d+(?:\.\d+)?)%", output)
    return f"; coverage {float(matches[-1]):.1f}%" if matches else ""


def _step_semgrep() -> _StepResult:
    """Run Semgrep AI code review; skip if not installed."""
    result = _StepResult("[PHASE 1] Semgrep (AI review)")
    t0 = time.monotonic()
    ok, note = _ensure_cli_tool(
        binary_name="semgrep",
        module_name="semgrep",
        pip_package="semgrep",
        label="semgrep",
    )
    if not ok:
        result.skipped = True
        result.note = note
        result.duration = time.monotonic() - t0
        return result
    if not _is_https_reachable("semgrep.dev"):
        result.warn = True
        result.note = "semgrep produced no output (rc=N/A) — network/TLS unavailable (preflight)"
        result.duration = time.monotonic() - t0
        return result
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    semgrep_cmd = ["semgrep"] if _binary_available("semgrep") else [sys.executable, "-m", "semgrep"]
    rc, output = _run(
        semgrep_cmd
        + [
            "--config=p/default",
            "--json",
            "--output",
            str(_RESULTS_DIR / "semgrep.json"),
            "--exclude=.venv,.venv_test,.venv_ci",
            "--exclude=test-results",
            ".",
        ],
        timeout=120,
    )
    if "[TIMEOUT]" in output:
        result.skipped = True
        result.note = "timed out (>120s) — skipped"
        result.duration = time.monotonic() - t0
        return result
    result.duration = time.monotonic() - t0
    json_file = _RESULTS_DIR / "semgrep.json"
    if not json_file.exists():
        # Semgrep exited without writing output — typically a network or auth failure
        # when downloading cloud rules (p/default requires internet + optional login).
        result.warn = True
        result.note = (
            f"semgrep produced no output (rc={rc}) — network unavailable or authentication required (semgrep login)"
        )
        _log_verbose(output)
        return result
    try:
        data = json.loads(json_file.read_text(encoding="utf-8"))
        findings = data.get("results", [])
        errors = [f for f in findings if f.get("extra", {}).get("severity") == "ERROR"]
        warns = [f for f in findings if f.get("extra", {}).get("severity") == "WARNING"]
        if errors:
            result.ok = False
            result.note = f"{len(errors)} error(s), {len(warns)} warning(s)"
        elif warns:
            result.ok = True
            result.warn = True  # advisory findings — non-blocking
            result.note = f"0 errors, {len(warns)} warning(s)"
        else:
            result.ok = True
            result.note = f"{len(findings)} finding(s), none critical"
    except Exception as exc:
        # JSON exists but is malformed — log content for diagnosis, never block.
        result.warn = True
        result.note = f"semgrep.json parse failed (rc={rc}): {exc!s:.120}"
        _log_verbose(output)
    return result


def _step_pyright() -> _StepResult:
    """Run pyright AI type inference; skip if not installed."""
    result = _StepResult("[PHASE 1] pyright (AI types)")
    t0 = time.monotonic()
    ok, note = _ensure_cli_tool(
        binary_name="pyright",
        module_name="pyright",
        pip_package="pyright",
        label="pyright",
    )
    if not ok:
        result.skipped = True
        result.note = note
        result.duration = time.monotonic() - t0
        return result
    has_bin = _binary_available("pyright")
    cmd = (
        ["pyright", "--outputjson", "--pythonpath", sys.executable, "--project", str(_PYPROJECT)]
        if has_bin
        else [
            sys.executable,
            "-m",
            "pyright",
            "--outputjson",
            "--pythonpath",
            sys.executable,
            "--project",
            str(_PYPROJECT),
        ]
    )
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(_HERE),
    )
    result.duration = time.monotonic() - t0
    (_RESULTS_DIR / "pyright.json").write_text(proc.stdout or "{}", encoding="utf-8")
    if proc.stderr:
        (_RESULTS_DIR / "pyright.stderr.txt").write_text(proc.stderr, encoding="utf-8")
    try:
        if not (proc.stdout or "").strip():
            result.ok = True
            if proc.returncode != 0:
                result.note = "pyright advisory only: no JSON output"
            else:
                result.note = "pyright advisory only: 0 type issues, 0 warnings"
            return result

        data = json.loads(proc.stdout)
        summary = data.get("summary", {})
        errors = summary.get("errorCount", 0)
        warns = summary.get("warningCount", 0)
        result.ok = True
        if errors:
            result.warn = True
            result.note = f"pyright advisory only: {errors} type issue(s), {warns} warning(s)"
        else:
            result.note = (
                f"pyright advisory only: 0 type issues, {warns} warning(s)"
                if warns
                else "pyright advisory only: 0 type issues, 0 warnings"
            )
    except Exception:
        result.ok = True
        result.note = "pyright advisory only: output parse failed"
    return result


# ---------------------------------------------------------------------------
# Phase 2 step — live tests via venv pytest
# ---------------------------------------------------------------------------


_PYTEST_OPTIONS_WITH_VALUE = {
    "--basetemp",
    "--cov",
    "--cov-report",
    "--junit-xml",
    "--junitxml",
    "--maxfail",
    "--rootdir",
    "--tb",
    "-k",
    "-m",
    "-n",
}


def _has_explicit_pytest_selection(args: list[str]) -> bool:
    """Return True when forwarded pytest args include a positional test selector."""
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg == "--":
            continue
        if arg in _PYTEST_OPTIONS_WITH_VALUE:
            skip_next = True
            continue
        if any(arg.startswith(f"{option}=") for option in _PYTEST_OPTIONS_WITH_VALUE if option.startswith("--")):
            continue
        if arg.startswith("-"):
            continue
        return True
    return False


def _clean_pytest_remainder(args: list[str] | None) -> list[str]:
    """Remove argparse's option separator before forwarding arguments to pytest."""
    return [arg for arg in (args or []) if arg != "--"]


def _has_explicit_coverage_option(args: list[str]) -> bool:
    """Return True when forwarded pytest args explicitly request coverage behavior."""
    return any(arg == "--no-cov" or arg == "--cov" or arg.startswith("--cov") for arg in args)


def _default_live_coverage_args() -> list[str]:
    """Return live-stage coverage XML args that collect diagnostics without blocking compliance."""
    return [
        "--cov=helpers",
        "--cov-append",
        f"--cov-report=xml:{_RESULTS_DIR / 'coverage-combined.xml'}",
        "--cov-fail-under=0",
    ]


def run_pytest(extra_args: list[str]) -> int:
    """Run pytest inside the virtual environment and return its exit code."""
    cmd = [str(_venv_python(VENV)), "-m", "pytest"] + extra_args
    cmd = leased_python_command(cmd, os.environ.get("IJT_RUN_LEASES"))
    logger.info("Running: %s", " ".join(str(c) for c in cmd))
    result = subprocess.run(cmd, cwd=_HERE, check=False)
    return result.returncode


def _step_live_tests(extra_pytest_args: list[str], skip_server_check: bool) -> _StepResult:
    """Run the full live test suite via venv pytest.

    The unit stage owns the hard coverage gate. Live specification tests still
    collect helper coverage diagnostics by default, but force fail-under to 0
    so an otherwise passing server-facing compliance run is not failed by the
    live coverage shape.
    """
    result = _StepResult("[PHASE 2] pytest live")
    t0 = time.monotonic()

    if not skip_server_check:
        host, port = _parse_server_url()
        if not _is_port_reachable(host, port):
            result.skipped = True
            result.note = f"server not reachable at {host}:{port}"
            result.duration = time.monotonic() - t0
            return result
    live_selection_args = list(extra_pytest_args)
    if not _has_explicit_pytest_selection(live_selection_args):
        live_selection_args.append("specification_tests")

    _print_test_count(live_selection_args)

    cov_args: list[str] = []
    if _tool_available("pytest_cov") and not _has_explicit_coverage_option(live_selection_args):
        cov_args = _default_live_coverage_args()

    rc = run_pytest(live_selection_args + cov_args)
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    if not result.ok:
        result.note = f"pytest exited with code {rc}"
    return result


def _step_model_inventory(endpoint: str) -> _StepResult:
    """Create the mandatory read-only Phase 2 address-space inventory."""
    from helpers.model_inventory import write_model_inventory

    result = _StepResult("Read-only model inventory")
    started = time.monotonic()
    try:
        inventory = write_model_inventory(endpoint, _RESULTS_DIR / "model-inventory.json")
        warning_count = len(inventory["server_inventory"]["warnings"])
        result.ok = warning_count == 0
        result.warn = warning_count > 0
        result.note = f"{inventory['server_inventory']['node_count']} nodes, {warning_count} warnings"
    except Exception as exc:  # noqa: BLE001 - report a required Phase 2 artifact failure
        result.note = f"{type(exc).__name__}: {exc}"
    result.duration = time.monotonic() - started
    return result


def _default_excel_mode() -> str:
    """Default Excel behavior: generate a non-fatal workbook for every run."""
    return "always"


def _summarize_skip_reason(message: str) -> str:
    """Return the compact skip reason shown in the runner summary."""
    from helpers.cu_registry import (
        cu_key_for_method,
        format_cu_not_supported,
        format_method_not_supported,
    )
    from helpers.report_scoring import format_primary_reason_note

    msg = message.removeprefix("Skipped: ").strip()
    reason_lower = msg.lower()

    if reason_lower.startswith("companion spec profile note - optional "):
        return "Companion spec profile note: optional method checks are tracked by dedicated CUs"
    if reason_lower.startswith("companion spec profile note -"):
        return "Companion spec profile note"

    cu_match = re.search(r"Conformance unit '([^']+)'", msg)
    if cu_match:
        cu_or_display = cu_match.group(1)
        reason = (
            f"Conformance unit '{cu_or_display}' is not supported NOT SUPPORTED"
            if cu_or_display.startswith("IJT ")
            else format_cu_not_supported(cu_or_display)
        )
        return format_primary_reason_note("not_supported", "Not Supported", reason)

    method_match = re.search(
        r"Optional (?:[A-Za-z]+Management )?method '([^']+)'\s*:\s*Not Supported",
        msg,
        re.IGNORECASE,
    )
    if method_match:
        return format_primary_reason_note(
            "not_supported", "Not Supported", format_method_not_supported(method_match.group(1))
        )

    method_match = re.search(r"^([A-Za-z][A-Za-z0-9_]*)\s+method\s*:\s*Not Supported\b", msg, re.IGNORECASE)
    if method_match:
        return format_primary_reason_note(
            "not_supported", "Not Supported", format_method_not_supported(method_match.group(1))
        )

    method_match = re.search(r"^'([^']+)'\s*:\s*Not Supported\b", msg, re.IGNORECASE)
    if method_match and cu_key_for_method(method_match.group(1)):
        return format_primary_reason_note(
            "not_supported", "Not Supported", format_method_not_supported(method_match.group(1))
        )

    method_match = re.search(r"^([A-Za-z][A-Za-z0-9_]*)\s*:\s*Not Supported\b", msg, re.IGNORECASE)
    if method_match and cu_key_for_method(method_match.group(1)):
        return format_primary_reason_note(
            "not_supported", "Not Supported", format_method_not_supported(method_match.group(1))
        )

    if msg.startswith(("Method '", "Methods '", "Conformance unit '")):
        return format_primary_reason_note("not_supported", "Not Supported", msg)

    not_supported_index = msg.upper().find(" NOT SUPPORTED")
    if not_supported_index >= 0 and msg.startswith("IJT "):
        return format_primary_reason_note(
            "not_supported",
            "Not Supported",
            msg[: not_supported_index + len(" NOT SUPPORTED")],
        )

    return msg


def _print_live_test_counts(cu_json_path: Path, junit_xml_path: Path | None) -> None:
    """Print unique live test totals and per-CU coverage counts for the legacy Phase 2 path."""
    from helpers.cu_test_counts import load_test_count_summary, render_console_lines

    summary = load_test_count_summary(cu_json_path, junit_xml_path)
    if summary is None:
        return
    _log("  Test counts (each test counted once; CU rows overlap):")
    for line in render_console_lines(summary, indent="    "):
        _log(line)


def _print_skip_reason_summary(junit_xml_path: Path | None) -> None:
    """Parse a pytest JUnit XML and print a grouped skip-reason summary.

    Helps catch regressions where a new skip reason appears or skip volume
    grows unexpectedly.  Printed only when there are skipped test cases.
    """
    from collections import Counter

    from defusedxml import ElementTree as ET
    from defusedxml.common import DefusedXmlException

    if junit_xml_path is None or not junit_xml_path.exists():
        return
    try:
        tree = ET.parse(junit_xml_path)
    except (ET.ParseError, DefusedXmlException):
        return

    reasons: Counter[str] = Counter()
    for testcase in tree.iter("testcase"):
        skip_el = testcase.find("skipped")
        if skip_el is None:
            continue
        # pytest sets the skip reason in 'message'; fall back to element text
        msg = (skip_el.get("message") or "").strip()
        if not msg:
            msg = (skip_el.text or "").strip()
        msg = _summarize_skip_reason(msg)
        # Truncate long reasons to keep the table readable
        reason = msg[:80] + "…" if len(msg) > 80 else msg
        reasons[reason or "(no reason)"] += 1

    if not reasons:
        return

    total_skipped = sum(reasons.values())
    _log(f"  Skip reason summary ({total_skipped} total):")
    for reason, count in reasons.most_common():
        _log(f"    {count:>5}  {reason}")


def _resolve_junit_xml_path(explicit_junit_xml: str | None) -> Path | None:
    """Pick the best available JUnit XML produced by this run.

    Explicit paths (via --junit-xml) are trusted unconditionally.
    Auto-detected candidates are checked in priority order, including target
    server execution output directories.
    """
    if explicit_junit_xml:
        p = Path(explicit_junit_xml)
        return p if p.exists() else None
    candidates = [
        _DEFAULT_JUNIT,
        _RESULTS_DIR / "pytest-live.xml",
        _RESULTS_DIR / "target-server-cu" / "spec-tests.xml",
        _RESULTS_DIR / "spec-tests.xml",
        _RESULTS_DIR / "pytest-unit.xml",
        _RESULTS_DIR / "pytest.xml",
    ]
    if _RESULTS_DIR.exists():
        candidates.extend(sorted(_RESULTS_DIR.glob("**/spec-tests.xml"), reverse=True))

    for path in candidates:
        if not path.exists():
            continue
        if _RUN_START and path.stat().st_mtime < _RUN_START:
            print(f"  [excel] Skipping stale {path.name} (predates this run)")
            continue
        return path
    return None


def _step_excel_report(
    xml_path: Path,
    out_path: Path,
    *,
    tests_passed: bool,
    qualification_incomplete: bool = False,
) -> _StepResult:
    """Generate Excel report from JUnit XML. Failures here are advisory only."""
    result = _StepResult("[POST] Excel report")
    t0 = time.monotonic()
    capabilities_path = os.environ.get("OPCUA_CAPABILITIES_FILE")
    if not capabilities_path and _RUNNER_SET_CAPABILITIES_FILE and _SIMULATOR_MANIFEST.exists():
        capabilities_path = str(_SIMULATOR_MANIFEST)

    cu_json_candidates = [
        xml_path.parent / "cu-coverage-report.json",
        _RESULTS_DIR / "cu-coverage-report.json",
        _RESULTS_DIR / "target-server-cu" / "cu-coverage-report.json",
    ]
    cu_json = next((c for c in cu_json_candidates if c.exists()), None)

    target_report_candidates = [
        xml_path.parent / "target-server-cu-report.json",
        _RESULTS_DIR / "target-server-cu" / "target-server-cu-report.json",
    ]
    target_report = next((t for t in target_report_candidates if t.exists()), None)

    cmd = [
        str(_venv_python(VENV)),
        str(_HERE / "scripts" / "make_excel_report.py"),
        "--xml",
        str(xml_path),
        "--out",
        str(out_path),
        "--run-result",
        "incomplete" if qualification_incomplete else "passed" if tests_passed else "failed",
        "--write-baseline",
    ]
    if capabilities_path:
        cmd.extend(["--capabilities", capabilities_path])
    if cu_json:
        cmd.extend(["--cu-json", str(cu_json)])
    if target_report:
        cmd.extend(["--target-report", str(target_report)])

    rc, output = _run(cmd, cwd=_HERE)
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    if result.ok:
        result.note = str(out_path)
    else:
        result.note = f"non-fatal (exit {rc})"
        if output.strip():
            _log(output.strip())
    return result


def _maybe_generate_excel(
    excel_mode: str,
    tests_passed: bool,
    explicit_junit_xml: str | None,
    excel_out: str | None,
    *,
    target_evidence_mode: bool = False,
    qualification_incomplete: bool = False,
) -> _StepResult | None:
    """Generate (or skip) Excel report according to selected mode.

    This is the *simulator* workbook step: it writes ``test-results/report.xlsx``
    and refreshes the shared regression baseline ``test-results/report-baseline.json``.
    A Target Server (``--profile``/``--endpoint``) run must never feed its own
    results into that baseline, so return None without a redundant summary row.
    The target run reports its own ``report-controller.xlsx`` generation instead.
    """
    if target_evidence_mode:
        return None

    result = _StepResult("[POST] Excel report")
    t0 = time.monotonic()

    if excel_mode == "never":
        result.skipped = True
        result.note = "disabled (--excel=never)"
        result.duration = time.monotonic() - t0
        return result

    if excel_mode == "on-success" and (not tests_passed or qualification_incomplete):
        result.skipped = True
        result.note = (
            "qualification incomplete; skipped (--excel=on-success)"
            if qualification_incomplete
            else "tests failed; skipped (--excel=on-success)"
        )
        result.duration = time.monotonic() - t0
        return result

    xml_path = _resolve_junit_xml_path(explicit_junit_xml)
    if xml_path is None:
        result.skipped = True
        result.note = "no JUnit XML found"
        result.duration = time.monotonic() - t0
        return result

    out_path = Path(excel_out) if excel_out else _DEFAULT_EXCEL_OUT
    return _step_excel_report(
        xml_path,
        out_path,
        tests_passed=tests_passed,
        qualification_incomplete=qualification_incomplete,
    )


# ---------------------------------------------------------------------------
# Target Server (--profile / --endpoint) step — single execution path
# via helpers.target_server_execution
# ---------------------------------------------------------------------------


def _step_target_run(plan: RunPlan, *, excel_mode: str = "always", excel_out: str | None = None) -> _StepResult:
    """Run the Target Server CU profile/endpoint execution path directly (no subprocess).

    Single execution path for --profile / --endpoint runs, whether used with
    the default full-validation flow, --phase2 (preflight+specs+evidence),
    or --preflight-only (classification only). Delegates entirely to
    helpers.target_server_execution.run_preflight / run_automated so there is
    exactly one implementation of Target Server CU preflight, scoring, and
    evidence reporting.

    ``excel_mode``/``excel_out`` forward the ``--excel``/``--excel-out`` flags so
    a target run honours them and writes its workbook inside its own evidence
    directory instead of overwriting shared simulator artifacts.
    """
    from helpers.cu_coverage_report import INCOMPLETE_EXIT_CODE
    from helpers.target_server_execution import configure_colour, run_automated, run_preflight

    configure_colour(_USE_COLOUR and "NO_COLOR" not in os.environ)

    label = "[TARGET SERVER] preflight" if plan.preflight_only else "[TARGET SERVER] CU run"
    result = _StepResult(label)
    t0 = time.monotonic()

    if plan.profile is None:
        # Guarded by main(): _step_target_run is only called when
        # plan.target_evidence_mode is True, which always implies a profile.
        raise RuntimeError("_step_target_run called without a resolved Target Server profile")

    # Use a unique timestamped subdirectory for each target run so evidence
    # from different runs never overwrites each other.  A ``latest`` symlink
    # (or junction) is updated to point to the newest run.
    base_output = plan.output_dir or plan.profile.output_dir_path(base_dir=_HERE)
    profile_name = _filesystem_profile_name(plan.profile.source_path)
    output_dir = _ISOLATED_RESULTS or _make_unique_run_dir(base_output, profile_name)

    _log(f"  Endpoint:      {plan.endpoint or '<not set>'}  (source: {plan.endpoint_source})")
    _log(f"  Capabilities:  {plan.capabilities_file or '<default>'}  (source: {plan.capabilities_source})")
    _log(f"  Output dir:    {output_dir}")

    if plan.preflight_only:
        rc = run_preflight(plan.profile, output_dir, interactive_prompts=plan.interactive_prompts)
    else:
        rc = run_automated(
            plan.profile,
            output_dir,
            mode=plan.mode,
            interactive_prompts=plan.interactive_prompts,
            skip_spec_tests=plan.skip_spec_tests,
            spec_tests_timeout=plan.spec_tests_timeout,
            verbose=plan.verbose,
            excel_mode=excel_mode,
            excel_out=excel_out,
        )

    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    result.incomplete = rc == INCOMPLETE_EXIT_CODE
    result.note = (
        f"execution completed; qualification INCOMPLETE (exit {rc}); evidence: {output_dir}"
        if result.incomplete
        else f"evidence: {output_dir}"
    )
    return result


def _apply_plan_runtime_env_overrides(plan: RunPlan) -> None:
    """Forward resolved capability/tool/process overrides to child pytest processes.

    Used for the legacy simulator/plain-pytest Phase 2 path (target_evidence_mode
    is False), where specification_tests/ conftest reads these values straight
    from the ambient environment rather than from a loaded profile.
    """
    if plan.capabilities_file:
        os.environ["OPCUA_CAPABILITIES_FILE"] = plan.capabilities_file
    if plan.tool_product_instance_uri:
        os.environ["OPCUA_TOOL_PRODUCT_INSTANCE_URI"] = plan.tool_product_instance_uri
    if plan.joining_process_id:
        os.environ["OPCUA_JOINING_PROCESS_ID"] = plan.joining_process_id
    if plan.joining_process_origin_id:
        os.environ["OPCUA_JOINING_PROCESS_ORIGIN_ID"] = plan.joining_process_origin_id


# ---------------------------------------------------------------------------
# Stable subcommands: run / inspect / init-profile / refresh-profile
# ---------------------------------------------------------------------------
# Run/inspect/init-profile wrap the existing execution and discovery paths.
# Refresh-profile reviews local identifier changes using the same discovery API.


def _subcommand_inspect(endpoint: str, profile_path: str | None) -> int:
    """Read-only discovery + model inventory — no state changes.

    Usage:
        python run_all_tests.py inspect --endpoint opc.tcp://host:port
        python run_all_tests.py inspect --profile controller.sut.yaml
    """
    ensure_venv()
    install_requirements()
    _relaunch_if_needed()

    from helpers.model_inventory import write_model_inventory
    from helpers.target_server_execution import run_discover_target

    if not endpoint and profile_path:
        from pathlib import Path as _P

        from helpers.sut_manifest import load_sut_manifest

        try:
            m = load_sut_manifest(_P(profile_path))
            endpoint = m.to_execution_profile().target.endpoint
        except Exception as exc:  # noqa: BLE001
            _log(_c(_ANSI_RED, f"[ERROR] Could not read profile endpoint: {exc}"))
            return 2

    if not endpoint or "<" in endpoint:
        _log(
            _c(
                _ANSI_RED,
                "[ERROR] inspect requires a reachable endpoint (--endpoint or profile target.endpoint)",
            )
        )
        return 2

    _section(f"inspect — {endpoint}")

    # 1. Discover tools/processes (read-only, never changes state)
    security = None
    if profile_path:
        from helpers.connection_security import connection_security_from_manifest_path

        security = connection_security_from_manifest_path(profile_path)
    rc = run_discover_target(endpoint, security=security)

    # 2. Read-only model inventory
    out_path = _RESULTS_DIR / "inspect-model-inventory.json"
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        inv = write_model_inventory(endpoint, out_path, security=security)
        node_count = inv["server_inventory"]["node_count"]
        warn_count = len(inv["server_inventory"]["warnings"])
        _log(f"\n  Model inventory: {node_count} server nodes, {warn_count} warning(s)")
        _log(f"  Written to: {out_path}")
    except Exception as exc:  # noqa: BLE001
        _log(_c(_ANSI_YELLOW, f"  [WARN] Model inventory failed: {exc}"))
        rc = rc or 1

    return rc


def _subcommand_init_profile(endpoint: str, output_path: str) -> int:
    """Discover the target server and generate a pre-filled *.sut.yaml manifest.

    Usage:
        python run_all_tests.py init-profile --endpoint opc.tcp://host:port --output controller.sut.yaml
    """
    ensure_venv()
    install_requirements()
    _relaunch_if_needed()

    import asyncio

    from helpers.sut_manifest import render_manifest_yaml
    from helpers.target_server_execution import async_discover_target_server

    if not endpoint or "<" in endpoint:
        _log(_c(_ANSI_RED, "[ERROR] init-profile requires a valid --endpoint URL"))
        return 2

    out = Path(output_path)
    if out.exists():
        _log(
            _c(
                _ANSI_RED,
                f"[ERROR] Output file already exists: {out}. Remove it or choose another path.",
            )
        )
        return 2

    _section(f"init-profile — {endpoint}")
    _log("  Connecting to server (read-only) …")
    try:
        data = asyncio.run(async_discover_target_server(endpoint, timeout=15.0))
    except Exception as exc:  # noqa: BLE001
        _log(_c(_ANSI_RED, f"  [ERROR] Discovery failed: {exc}"))
        return 1

    if data.get("error"):
        _log(_c(_ANSI_RED, f"  [ERROR] {data['error']}"))
        return 1

    tools = data.get("tools", [])
    processes = data.get("processes", [])
    piu = tools[0]["product_instance_uri"] if tools else "<product-instance-uri>"

    _log(f"  Discovered {len(tools)} tool(s) and {len(processes)} process(es)")

    # Build a manifest from the remote_start_multi_operation template and
    # patch the discovered endpoint and PIU into the content.
    template_text = render_manifest_yaml("remote_start_multi_operation")
    template_text = template_text.replace("opc.tcp://<target-server-host>:40451", endpoint, 1)
    template_text = template_text.replace("<ProductInstanceUri-of-the-tightening-controller>", piu, 1)

    # Append the discovered process suggestion as a YAML comment block so the
    # tester can copy-paste the approved process IDs into the selection section.
    suggestion_yaml = data.get("suggested_yaml", "")
    if suggestion_yaml:
        comment_lines = "\n".join(f"# {line}" if line.strip() else "#" for line in suggestion_yaml.splitlines())
        template_text = (
            template_text.rstrip()
            + "\n\n"
            + "# ── Discovered processes (copy approved IDs into the selection section above) ──\n"
            + comment_lines
            + "\n"
        )

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(template_text, encoding="utf-8")
    _log(_c(_ANSI_GREEN, f"\n  Manifest written to: {out}"))
    _log("  Review the file, fill in any <placeholder> values, then run:")
    _log(f"    python run_all_tests.py run --profile {out}")
    return 0


def _subcommand_refresh_profile(profile_path: str) -> int:
    """Read the live catalog and review an atomic local process-reference refresh."""
    if not sys.stdin.isatty():
        _log(
            _c(
                _ANSI_RED,
                "[ERROR] refresh-profile requires an interactive terminal; no changes made.",
            )
        )
        return 2
    # Reuse the prepared environment, without installing tools or cleaning artifacts.
    _relaunch_if_needed()

    import asyncio

    import yaml
    from asyncua.ua.uaerrors import UaError

    from helpers.connection_security import (
        connection_security_from_manifest,
        default_credential_prompt,
    )
    from helpers.profile_refresh import guide_process_refresh, parse_refresh_manifest
    from helpers.target_server_execution import async_discover_target_server

    try:
        path = Path(profile_path).resolve(strict=True)
        original = path.read_bytes()
        manifest = parse_refresh_manifest(original.decode("utf-8"), path)
        endpoint = manifest.endpoint
        if manifest.is_auto_simulator or not endpoint.startswith("opc.tcp://") or "<" in endpoint:
            raise ValueError("refresh-profile requires an external profile with its actual connection.endpoint.")
        _section(f"refresh-profile - {endpoint}")
        _log("  Reading GetJoiningProcessList only; no controller state changes or test workloads.")
        security = connection_security_from_manifest(manifest)
        tool_selector = manifest.data["workflows"]["tool_selector"]
        tool_uri = tool_selector["product_instance_uri"]
        discover_kwargs: dict = {
            "timeout": 15.0,
            "security": security,
            "prompt": default_credential_prompt,
            "expected_tool_uri": tool_uri,
        }
        if tool_selector.get("policy", "first_ready") != "first_ready":
            discover_kwargs["tool_policy"] = tool_selector["policy"]
        data = asyncio.run(async_discover_target_server(endpoint, **discover_kwargs))
        if data.get("error"):
            raise ValueError(f"Discovery failed: {data['error']}")
        if not data.get("tools"):
            raise ValueError("No Tool ProductInstanceUri discovered; nothing refreshed.")
        if tool_uri and not any(tool.get("product_instance_uri") == tool_uri for tool in data.get("tools", [])):
            raise ValueError("Discovered Tool ProductInstanceUri does not match the profile; nothing refreshed.")
        return guide_process_refresh(path, original, data.get("processes", []), emit=_log)
    except (EOFError, KeyboardInterrupt):
        _log("Refresh interrupted; check the local profile. No test workload was started.")
        return 1
    except (OSError, ValueError, RuntimeError, UaError, yaml.YAMLError) as exc:
        _log(_c(_ANSI_RED, f"[ERROR] Profile refresh stopped: {exc}"))
        return 2


def _safe_dir_component(name: str) -> str:
    """Return *name* with characters that are illegal in a Windows directory removed."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return cleaned or "default"


def _filesystem_profile_name(source_path: str | None) -> str:
    """Return one legal directory name for a target-run evidence folder.

    A real manifest contributes its filename stem. An ad-hoc ``--endpoint`` run
    has no file; ``build_default_profile`` labels that case ``<default>`` (other
    in-memory profiles use the same ``<...>`` form). Those labels are not
    filenames, and ``<`` / ``>`` are illegal in a Windows directory name.
    """
    source = (source_path or "").strip()
    if source and not (source.startswith("<") and source.endswith(">")):
        name = Path(source).stem
    else:
        name = "default"
    return _safe_dir_component(name)


def _make_unique_run_dir(base_dir: Path, profile_name: str) -> Path:
    """Return a timestamped subdirectory under *base_dir* for one target run.

    Pattern: <base_dir>/<profile_name>/<YYYYMMDD-HHMMSS>-<unique-id>/
    A ``latest`` symlink (or junction on Windows) is updated to point to it.
    """
    import datetime

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    profile_name = _safe_dir_component(profile_name)
    run_dir = unique_directory(base_dir / profile_name, prefix=f"{stamp}-")

    latest_link = base_dir / profile_name / "latest"
    # Write a ``latest-run.json`` inside the new dir so the path is always
    # discoverable even without symlink support (e.g. Windows non-admin).
    (run_dir / "latest-run.json").write_text(
        json.dumps({"run_dir": str(run_dir), "profile": profile_name, "timestamp": stamp}, indent=2),
        encoding="utf-8",
    )
    # Best-effort symlink/junction to ``latest``; silently skip on failure.
    if latest_link.is_symlink() or latest_link.exists():
        try:
            latest_link.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        if sys.platform == "win32":
            latest_link.symlink_to(run_dir, target_is_directory=True)
        else:
            latest_link.symlink_to(run_dir)
    except (OSError, NotImplementedError):
        pass  # symlinks need admin rights on some Windows configurations; skip silently

    return run_dir


def _handle_subcommands(argv: list[str] | None = None) -> int | None:
    """Detect and handle stable subcommands (run/inspect/init-profile/refresh-profile).

    Returns an exit code when a subcommand was handled, or None when
    the caller should fall through to the legacy flag-based parser.
    """
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] not in {"run", "inspect", "init-profile", "refresh-profile"}:
        return None

    sub = args[0]
    rest = args[1:]

    sub_parser = argparse.ArgumentParser(
        prog=f"run_all_tests.py {sub}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    if sub == "inspect":
        sub_parser.description = (
            "Read-only server inspection: discover tools/processes and capture model inventory.\n"
            "No state is changed. Safe to run against any live server."
        )
        sub_parser.add_argument("--endpoint", metavar="URL", default="", help="OPC UA server endpoint URL")
        sub_parser.add_argument(
            "--profile",
            metavar="FILE",
            default=None,
            help="*.sut.yaml manifest (endpoint taken from it)",
        )
        parsed = sub_parser.parse_args(rest)
        return _subcommand_inspect(parsed.endpoint, parsed.profile)

    if sub == "init-profile":
        sub_parser.description = (
            "Discover a live server and generate a pre-filled *.sut.yaml manifest.\n"
            "Review and approve the generated file before running full validation."
        )
        sub_parser.add_argument("--endpoint", metavar="URL", required=True, help="OPC UA server endpoint URL")
        sub_parser.add_argument("--output", metavar="FILE", required=True, help="Output *.sut.yaml path")
        parsed = sub_parser.parse_args(rest)
        return _subcommand_init_profile(parsed.endpoint, parsed.output)

    if sub == "refresh-profile":
        sub_parser.description = (
            "Read the profile's live process catalog and review exact process references together.\n"
            "Preview identifier-only edits, then type confirmation to save the local profile atomically.\n"
            "Interactive only; no joining methods, test workloads or approval changes."
        )
        sub_parser.add_argument("--profile", metavar="FILE", required=True, help="Local SUT manifest to review")
        parsed = sub_parser.parse_args(rest)
        return _subcommand_refresh_profile(parsed.profile)

    if sub == "run":
        # Map ``run [options]`` to the existing flag-based parser by re-injecting args.
        # Supported shortcuts:
        #   run --profile FILE           -> full run with profile
        #   run --phase1                 -> static analysis only
        #   run --phase2 --profile FILE  -> spec tests + evidence only
        #   run --endpoint URL           -> ad-hoc endpoint
        sys.argv[1:] = rest  # replace argv so _build_parser().parse_args() picks them up
        return None  # fall through to existing main() logic

    return None  # unreachable but keeps mypy happy


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="IJT Test Client — venv setup, static analysis + live test orchestrator",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    group = p.add_mutually_exclusive_group()
    group.add_argument("--phase1", action="store_true", help="Static analysis only (no server)")
    group.add_argument("--phase2", action="store_true", help="Live tests only (server must be up)")
    p.add_argument(
        "--isolated-run",
        action="store_true",
        help="Run in a private workspace, automatically preparing the shared test environment if needed.",
    )
    p.add_argument("--target-alias", default="", help="Local operator label for an isolated target run.")
    group.add_argument(
        "--preflight-only",
        action="store_true",
        dest="preflight_only",
        help=(
            "Configuration/readiness/profile classification only — no Phase 1, no specification_tests, "
            "no state-changing execution. Requires --profile, --endpoint, or OPCUA_SERVER_URL."
        ),
    )
    p.add_argument("--junit-xml", metavar="FILE", help="Write JUnit XML report to FILE")
    p.add_argument(
        "--excel",
        choices=["never", "on-success", "always"],
        default=_default_excel_mode(),
        help=(
            "Generate Excel report after tests (non-fatal). Default: always. "
            "Also honoured by --profile/--endpoint target runs."
        ),
    )
    p.add_argument(
        "--excel-out",
        metavar="FILE",
        help=(
            f"Excel output path for the simulator workbook (default: {_DEFAULT_EXCEL_OUT}). "
            "For --profile/--endpoint runs the workbook is always written to "
            "<output-dir>/report-controller.xlsx; it is copied to FILE only when "
            "--excel-out is explicitly passed."
        ),
    )
    p.add_argument(
        "--auto-install-tools",
        action="store_true",
        default=_default_auto_install_tools(),
        help="Auto-install missing quality tools via pip (default: on locally, off in CI).",
    )
    p.add_argument(
        "--no-auto-install-tools",
        action="store_false",
        dest="auto_install_tools",
        help="Disable auto-install of missing quality tools.",
    )
    p.add_argument("--verbose", "-v", action="store_true", help="Verbose pytest output")
    p.add_argument(
        "--no-server-check",
        action="store_true",
        help="Skip pre-test OPC UA server reachability check",
    )
    p.add_argument(
        "--profile",
        metavar="FILE",
        default=None,
        help=(
            "Path to one SUT manifest (*.sut.yaml). No --phase1/--phase2/--preflight-only: "
            "runs Phase 1 + strict profile preflight + applicable specification_tests + target evidence. "
            "With --phase2: preflight + specs + evidence only. With --preflight-only: classification only."
        ),
    )
    p.add_argument(
        "--target-server-profile",
        metavar="FILE",
        dest="target_server_profile",
        default=None,
        help="DEPRECATED alias for --profile.",
    )
    p.add_argument(
        "--target-server-preflight-strict",
        action="store_true",
        dest="target_server_preflight_strict",
        help=("DEPRECATED and no longer needed: --profile preflight is always strict (blocking issues fail the run)."),
    )
    p.add_argument(
        "--endpoint",
        metavar="URL",
        default=None,
        help="Target Server endpoint override (e.g. opc.tcp://10.0.0.1:40451). Suppresses simulator auto-launch.",
    )
    p.add_argument(
        "--capabilities-file",
        metavar="FILE",
        dest="capabilities_file",
        default=None,
        help="Override the CU claim source with another *.sut.yaml manifest; environment: OPCUA_CAPABILITIES_FILE",
    )
    p.add_argument(
        "--tool-product-instance-uri",
        metavar="PIU",
        dest="tool_product_instance_uri",
        default=None,
        help="Override the Tool PIU; environment: OPCUA_TOOL_PRODUCT_INSTANCE_URI",
    )
    p.add_argument(
        "--joining-process-id",
        metavar="ID",
        dest="joining_process_id",
        default=None,
        help="Select one discovered JoiningProcess by stable ID; environment: OPCUA_JOINING_PROCESS_ID",
    )
    p.add_argument(
        "--joining-process-origin-id",
        metavar="ID",
        dest="joining_process_origin_id",
        default=None,
        help="Optional stable origin ID; environment: OPCUA_JOINING_PROCESS_ORIGIN_ID",
    )
    p.add_argument(
        "--mode",
        choices=["automated", "guided"],
        default="automated",
        help="Target Server execution mode for --profile/--endpoint runs (default: automated)",
    )
    p.add_argument(
        "--scoring-mode",
        choices=["diagnostic", "strict_profile", "acceptance"],
        default=None,
        help="Override the scoring mode from the profile",
    )
    p.add_argument(
        "--output-dir",
        metavar="DIR",
        dest="output_dir",
        default=None,
        help="Override the output directory for Target Server evidence reports",
    )
    p.add_argument(
        "--interactive-prompts",
        action="store_true",
        help="Enable interactive terminal prompts in --mode guided (Target Server runs)",
    )
    p.add_argument(
        "--skip-spec-tests",
        action="store_true",
        help=(
            "With --profile/--endpoint: skip the live specification_tests/ run, producing a "
            "classification-only evidence report. Has no effect in --preflight-only mode."
        ),
    )
    p.add_argument(
        "--spec-tests-timeout",
        metavar="SECONDS",
        dest="spec_tests_timeout",
        type=int,
        default=1800,
        help="Timeout in seconds for a --profile/--endpoint live specification_tests/ run (default: 1800)",
    )
    p.add_argument(
        "--discover-target",
        action="store_true",
        help="Connect to the target server, discover tools and joining processes, and print suggested YAML.",
    )
    p.add_argument(
        "pytest_args",
        nargs=argparse.REMAINDER,
        help="Extra args forwarded to pytest (phase 2 only; prefix with -- if they look like flags)",
    )
    return p


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    """Entry point; returns 0 on success, 1 on any failure, 2 on invalid CLI usage."""
    global _RUNNER_SET_CAPABILITIES_FILE, _RUN_START
    _RUN_START = time.time()
    _RUNNER_SET_CAPABILITIES_FILE = False
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

    # Check for stable subcommands before the legacy flag-based parser.
    subcommand_rc = _handle_subcommands()
    if subcommand_rc is not None:
        return subcommand_rc

    args = _build_parser().parse_args()
    _cleanup_caches(_HERE)  # pre-run: clear stale caches from interrupted runs
    global _USE_COLOUR, _AUTO_INSTALL_TOOLS, _VERBOSE

    _USE_COLOUR = sys.stdout.isatty() and (os.name != "nt" or _enable_ansi_windows())
    _prepare_tmp_dir()

    _VERBOSE = bool(args.verbose)
    _AUTO_INSTALL_TOOLS = bool(args.auto_install_tools)

    if args.isolated_run:
        _AUTO_INSTALL_TOOLS = False
    else:
        # Step 1: Ensure venv exists and all dependencies are installed
        ensure_venv()
        install_requirements()
        _ensure_precommit_hooks()

        # Step 2: Re-exec under the venv Python so all tools use the same interpreter
        _relaunch_if_needed()

    # Step 3: Resolve the run plan (profile loading needs the venv's PyYAML, so this
    # must happen after the relaunch above). One resolution, used for every decision
    # below — see helpers/runner_plan.py for the precedence rules.
    from helpers.runner_plan import RunnerConfigError, resolve_run_plan, with_resolved_endpoint
    from helpers.sut_manifest import SutManifestError
    from helpers.target_server_cu_config import TargetServerConfigError

    try:
        plan = _ISOLATED_PLAN or resolve_run_plan(args)
    except RunnerConfigError as exc:
        _log(_c(_ANSI_RED, f"[ERROR] Invalid CLI usage: {exc}"))
        return 2
    except (FileNotFoundError, SutManifestError, TargetServerConfigError) as exc:
        source = args.profile or args.target_server_profile
        if source:
            _log(_c(_ANSI_RED, f"[ERROR] Profile file: {source}"))
        reason = "not found" if isinstance(exc, FileNotFoundError) else "configuration error"
        _log(_c(_ANSI_RED, f"[ERROR] SUT manifest {reason}: {exc}"))
        _log("Review the named manifest field without relaxing claims, security or risk approvals.")
        if source:
            quoted_source = "'" + str(source).replace("'", "''") + "'"
            endpoint = ""
            if args.endpoint:
                endpoint = " --endpoint '" + args.endpoint.replace("'", "''") + "'"
            _log(f"Recheck only: python .\\run_all_tests.py run --profile {quoted_source}{endpoint} --preflight-only")
        return 2

    if getattr(args, "discover_target", False):
        endpoint = plan.endpoint
        if not endpoint or "<" in endpoint:
            _log(
                _c(
                    _ANSI_RED,
                    "[ERROR] --discover-target requires a valid --endpoint or profile target.endpoint",
                )
            )
            return 2
        from helpers.target_server_execution import run_discover_target

        discovery_security = None
        if plan.manifest is not None:
            from helpers.connection_security import connection_security_from_manifest

            discovery_security = connection_security_from_manifest(plan.manifest)
        return run_discover_target(endpoint, security=discovery_security)

    if plan.used_deprecated_profile_flag:
        _log(
            _c(
                _ANSI_YELLOW,
                "  [DEPRECATED] --target-server-profile is deprecated; use --profile instead.",
            )
        )
    if getattr(args, "target_server_preflight_strict", False):
        _log(
            _c(
                _ANSI_YELLOW,
                "  [DEPRECATED] --target-server-preflight-strict is no longer needed: "
                "--profile preflight is always strict.",
            )
        )

    run_phase1 = plan.run_phase1
    run_target = plan.run_target

    _prepare_results_dir()

    # Build pytest arg list from CLI flags + any raw remainder args
    extra_pytest_args = _clean_pytest_remainder(args.pytest_args)
    if args.verbose:
        extra_pytest_args = ["-v"] + extra_pytest_args
    if args.junit_xml:
        extra_pytest_args = [f"--junit-xml={args.junit_xml}"] + extra_pytest_args
    else:
        extra_pytest_args = [f"--junit-xml={_DEFAULT_JUNIT}"] + extra_pytest_args

    _banner("IJT Test Client — Test Suite")

    t_start = time.monotonic()
    results: list[_StepResult] = []
    server_proc: subprocess.Popen | None = None

    try:
        _section("Sanity Checks")
        results.extend(_sanity_checks())

        if run_phase1:
            _section("Phase 1: Static / Quality")
            results.append(_step_ruff_lint())
            results.append(_step_ruff_format())
            results.append(_step_mypy())
            results.append(_step_bandit())
            results.append(_step_pip_audit())
            results.append(_step_detect_secrets())
            results.append(_step_unit_tests())
            results.append(_step_semgrep())
            results.append(_step_pyright())

        if run_target:
            if plan.target_evidence_mode:
                _section("Target Server (--profile/--endpoint)")
                if plan.launch_simulator:
                    # lifecycle: auto_simulator — this runner owns the server process,
                    # or adopts one already listening on the default port.
                    _check_server(skip=args.no_server_check)
                    server_proc = _ensure_server()
                    plan = with_resolved_endpoint(plan, os.environ.get("OPCUA_SERVER_URL", ""))
                results.append(_step_target_run(plan, excel_mode=args.excel, excel_out=args.excel_out))
            else:
                _section("Phase 2: Live Tests")
                _apply_plan_runtime_env_overrides(plan)
                _check_server(skip=args.no_server_check)
                server_proc = _ensure_server()
                results.append(_step_model_inventory(os.environ.get("OPCUA_SERVER_URL", "opc.tcp://localhost:40462")))
                results.append(_step_live_tests(extra_pytest_args, skip_server_check=args.no_server_check))

    finally:
        if server_proc is not None:
            _log("  [server] Stopping simulator …")
            server_proc.terminate()
            try:
                server_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server_proc.kill()
            # Clean up env var and temp dir we set
            os.environ.pop("OPCUA_SERVER_URL", None)
            if _RUNNER_SET_CAPABILITIES_FILE:
                os.environ.pop("OPCUA_CAPABILITIES_FILE", None)
            global _server_tmp_dir
            if _server_tmp_dir:
                _safe_rmtree(_server_tmp_dir)
            _server_tmp_dir = None

    _divider()
    for r in results:
        r.print_line()

    counts, overall_status, exit_code = _summarize_results(results)
    passed = counts["passed"]
    warned = counts["warned"]
    failed = counts["failed"]
    skipped = counts["skipped"]
    incomplete = counts["incomplete"]
    any_failed = failed > 0
    any_incomplete = incomplete > 0

    excel_result = _maybe_generate_excel(
        args.excel,
        tests_passed=not any_failed and not any_incomplete,
        explicit_junit_xml=args.junit_xml,
        excel_out=args.excel_out,
        target_evidence_mode=run_target and plan.target_evidence_mode,
        qualification_incomplete=any_incomplete and not any_failed,
    )
    if excel_result is not None:
        excel_result.print_line()

    _divider()

    elapsed = time.monotonic() - t_start
    overall_colour = (
        _ANSI_RED if overall_status == "FAIL" else _ANSI_YELLOW if overall_status == "INCOMPLETE" else _ANSI_GREEN
    )
    overall = _c(overall_colour, overall_status)
    _log(
        f"  Result: {overall}  passed={passed}  warned={warned}  failed={failed}  "
        f"incomplete={incomplete}  skipped={skipped}  (elapsed: {elapsed:.1f}s)"
    )
    _log("  (Result counts runner steps above, not individual tests; live test and CU counts are reported separately.)")
    # Print skip-reason breakdown for the legacy simulator/plain-pytest Phase 2 path
    # (--profile/--endpoint runs report their own evidence summary instead).
    if run_target and not plan.target_evidence_mode:
        live_xml = Path(args.junit_xml) if args.junit_xml else _DEFAULT_JUNIT
        _print_live_test_counts(_RESULTS_DIR / "cu-coverage-report.json", live_xml)
        _print_skip_reason_summary(live_xml)
    _log(_c(_ANSI_CYAN, "═" * 52))
    _log("")

    _cleanup_caches(_HERE)
    return exit_code


def _force_rmtree(path: Path) -> None:
    """Remove a directory tree, handling Windows read-only / locked files."""
    if _deletes_disabled():
        logger.info("[cleanup] Preserving directory because IJT_RUNNER_NO_DELETE=1: %s", path)
        return
    import stat as _stat

    def _on_exc(func, fpath, exc):
        try:
            os.chmod(fpath, _stat.S_IWRITE)
            func(fpath)
        except OSError:
            time.sleep(0.05)
            with contextlib.suppress(OSError):
                func(fpath)

    shutil.rmtree(path, onexc=_on_exc)


def _cleanup_caches(root: Path) -> None:
    """Remove cache/bytecode artifacts after run. Reports in test-results/ are preserved."""
    if _deletes_disabled():
        logger.info("[cleanup] Preserving caches because IJT_RUNNER_NO_DELETE=1")
        return
    _SKIP = {
        "node_modules",
        ".git",
        ".state",
        "test-results",
        "tmp",
    }  # tmp is handled by _prepare_tmp_dir()
    _CACHE_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "htmlcov"}
    for dirpath, dirs, files in os.walk(root, topdown=True):
        dirs[:] = [d for d in dirs if d not in _SKIP and not d.startswith(".venv") and not d.startswith("venv")]
        for d in list(dirs):
            if d in _CACHE_DIRS or d.startswith("pytest-cache-files-") or d.startswith(".dotnet"):
                _force_rmtree(Path(dirpath) / d)
                dirs.remove(d)
        for f in files:
            if f == ".coverage" or f.startswith(".coverage.") or f.endswith(".pyc"):
                with contextlib.suppress(OSError):
                    _safe_unlink(Path(dirpath) / f)


def _prepared_environment_path() -> Path:
    return _OWNERSHIP_DIR / f"prepared-{VENV.name}.json"


def _verify_prepared_environment() -> None:
    try:
        expected = environment_fingerprint(_HERE, _venv_python(VENV))
        recorded = json.loads(_prepared_environment_path().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("The shared test environment has not been prepared for these dependencies.") from exc
    if not isinstance(recorded, dict) or recorded.get("fingerprint") != expected:
        raise RuntimeError("The prepared environment changed.")


@contextmanager
def _prepared_environment() -> Iterator[None]:
    with ExitStack() as held:
        # Serialize first-time setup, not the tests that follow it.
        with resource_lock(_OWNERSHIP_DIR / "environment-start.lock", timeout=120):
            try:
                _verify_prepared_environment()
            except RuntimeError as exc:
                if os.environ.get("SKIP_VENV_INSTALL") == "1":
                    raise RuntimeError(
                        f"{exc} Unset SKIP_VENV_INSTALL and rerun after other Test Client runs stop."
                    ) from exc
                _log(f"Preparing shared test environment automatically: {exc}")
                try:
                    with resource_lock(_OWNERSHIP_DIR / "test-client.lock"):
                        dependencies = {name: (_HERE / name).read_bytes() for name in ("pyproject.toml", "uv.lock")}
                        _sync_environment(VENV)
                        if any((_HERE / name).read_bytes() != content for name, content in dependencies.items()):
                            raise RuntimeError("Dependency files changed during preparation. Rerun the command.")
                        _prepared_environment_path().write_text(
                            json.dumps(
                                {
                                    "fingerprint": environment_fingerprint(_HERE, _venv_python(VENV)),
                                    "generation": os.urandom(16).hex(),
                                }
                            ),
                            encoding="utf-8",
                        )
                except ResourceInUse as busy:
                    raise RuntimeError(
                        "The test environment needs an update, but another run is using it. "
                        "Stop the other Test Client runs and rerun this command."
                    ) from busy
            held.enter_context(resource_lock(_OWNERSHIP_DIR / "test-client.lock", shared=True))
        yield


def _newest_report_mtime(directory: Path) -> float:
    newest = directory.stat(follow_symlinks=False).st_mtime
    pending = [directory]
    while pending:
        current = pending.pop()
        if current.is_symlink() or current.is_junction():
            raise OSError(f"Report directory contains a linked directory: {current}")
        with os.scandir(current) as entries:
            for entry in entries:
                path = Path(entry.path)
                if entry.is_symlink() or path.is_junction():
                    raise OSError(f"Report directory contains a linked artifact: {path}")
                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
    return newest


def _prune_lane_reports(active: Path) -> None:
    if _deletes_disabled():
        return
    lane = active.parent
    root = _HERE / "test-results" / "runs"
    if lane.parent != root:
        return
    locks = lane / ".run-locks"
    try:
        if any(path.is_symlink() or path.is_junction() for path in (root.parent, root, lane, locks)):
            raise OSError(f"Linked report lane or ownership directory: {lane}")
        with resource_lock(lane / ".retention.lock"), ExitStack() as held:
            completed: list[tuple[float, Path]] = []
            for candidate in sorted(lane.iterdir()):
                if candidate == active or not re.fullmatch(r"[0-9a-f]{32}", candidate.name):
                    continue
                try:
                    if candidate.is_symlink() or candidate.is_junction() or not candidate.is_dir():
                        continue
                    marker = candidate / "run-state.json"
                    lock = locks / f"{candidate.name}.lock"
                    if marker.is_symlink() or lock.is_symlink() or not marker.is_file() or not lock.is_file():
                        continue
                    state = json.loads(marker.read_text(encoding="utf-8"))
                    if not isinstance(state, dict) or state.get("runner") != "ijt-test-client":
                        continue
                    if state.get("status") not in {"passed", "not_passed"}:
                        continue
                    held.enter_context(resource_lock(lock))
                    completed.append((_newest_report_mtime(candidate), candidate))
                except (OSError, ValueError, RuntimeError) as exc:
                    logger.warning(
                        "Old reports retained because ownership or age could not be verified: %s: %s", candidate, exc
                    )
            if not completed:
                return
            newest_completed = max(completed, key=lambda item: (item[0], item[1].name))[1]
            cutoff = time.time() - _RUN_RETENTION_SECONDS
            for modified, candidate in completed:
                if candidate == newest_completed or modified >= cutoff:
                    continue
                try:
                    # The lease stays outside the deleted tree, including on Windows.
                    shutil.rmtree(candidate)
                except OSError as exc:
                    logger.warning("Old reports retained because deletion could not finish: %s: %s", candidate, exc)
    except (OSError, RuntimeError) as exc:
        logger.warning("Report retention skipped because lane ownership could not be verified: %s: %s", lane, exc)


def _run_isolated(args: argparse.Namespace) -> int:
    global _TMP_DIR, _RESULTS_DIR, _DEFAULT_JUNIT, _DEFAULT_EXCEL_OUT, _ISOLATED_RESULTS, _ISOLATED_PLAN

    if args.junit_xml or args.excel_out or args.auto_install_tools or args.discover_target:
        raise ValueError(
            "--isolated-run requires --no-auto-install-tools. "
            "Do not override --junit-xml or --excel-out or request discovery."
        )
    with ExitStack() as stack:
        stack.enter_context(resource_lock(_OWNERSHIP_DIR / "checkout.lock", shared=True))
        stack.enter_context(_prepared_environment())
        _relaunch_if_needed()
        from helpers.runner_plan import resolve_run_plan

        plan = resolve_run_plan(args)
        if plan.run_target and plan.profile is None and (args.profile or args.endpoint):
            raise ValueError("Cannot isolate an unresolved target profile.")
        endpoint = plan.endpoint if not plan.launch_simulator and plan.endpoint else _DEFAULT_SERVER_URL
        host, port, keys = target_identity(endpoint) if plan.run_target else ("quality", 0, ())
        source = plan.profile.source_path if plan.profile is not None else None
        alias = _safe_dir_component(args.target_alias or _filesystem_profile_name(source))
        target_name = _safe_dir_component(f"{alias}-{host}-{port}")
        base_output = plan.output_dir or (_HERE / "test-results" / "runs")
        target_paths = stack.enter_context(claim_targets(_OWNERSHIP_DIR, keys)) if keys else []
        _verify_prepared_environment()
        _ISOLATED_PLAN = plan
        _ISOLATED_RESULTS = unique_directory(base_output.resolve() / target_name)
        _RESULTS_DIR = _ISOLATED_RESULTS
        _TMP_DIR = _HERE / "tmp" / "runs" / _ISOLATED_RESULTS.name
        _TMP_DIR.mkdir(parents=True, exist_ok=False)
        run_lock = _TMP_DIR / "run.lock"
        stack.enter_context(resource_lock(run_lock, shared=True))
        report_lock = _RESULTS_DIR.parent / ".run-locks" / f"{_RESULTS_DIR.name}.lock"
        stack.enter_context(resource_lock(report_lock, shared=True))
        leases = [
            _OWNERSHIP_DIR / "checkout.lock",
            _OWNERSHIP_DIR / "test-client.lock",
            *target_paths,
            report_lock,
            run_lock,
        ]
        _DEFAULT_JUNIT = _RESULTS_DIR / "pytest-live.xml"
        _DEFAULT_EXCEL_OUT = _RESULTS_DIR / "report.xlsx"
        preserve_temp = _deletes_disabled()
        state = _TMP_DIR / "run-state.json"
        state.write_text(json.dumps({"status": "running", "reports": str(_RESULTS_DIR)}), encoding="utf-8")
        report_state = _RESULTS_DIR / "run-state.json"
        report_state.write_text(json.dumps({"runner": "ijt-test-client", "status": "running"}), encoding="utf-8")
        if plan.output_dir is None:
            _prune_lane_reports(_RESULTS_DIR)
        os.environ.update(
            {
                "IJT_ISOLATED_RUN_TMP": str(_TMP_DIR),
                "IJT_RUNNER_NO_DELETE": "1",
                "IJT_RUN_LEASES": json.dumps([str(path) for path in leases]),
                "IJT_RUN_TARGET_TOKENS": json.dumps(
                    {str(path): path.read_bytes()[1:].decode("ascii") for path in target_paths}
                ),
                "IJT_RUN_ENVIRONMENT": json.dumps(
                    {
                        "path": str(_prepared_environment_path()),
                        "content": _prepared_environment_path().read_text(encoding="utf-8"),
                    }
                ),
                "SKIP_VENV_INSTALL": "1",
                "COVERAGE_FILE": str(_TMP_DIR / ".coverage"),
                "MYPY_CACHE_DIR": str(_TMP_DIR / "mypy-cache"),
                "RUFF_CACHE_DIR": str(_TMP_DIR / "ruff-cache"),
                "TMP": str(_TMP_DIR),
                "TEMP": str(_TMP_DIR),
                "TMPDIR": str(_TMP_DIR),
            }
        )
        logger.info("Isolated target: %s (%s:%s)", alias, host, port)
        logger.info("Run-owned workspace: %s", _TMP_DIR)
        code = main()
        finished = {"runner": "ijt-test-client", "status": "passed" if code == 0 else "not_passed", "exit_code": code}
        state.write_text(json.dumps(finished), encoding="utf-8")
        report_state.write_text(json.dumps(finished), encoding="utf-8")
    if code == 0 and not preserve_temp:
        # Closing our own handle is necessary before deleting its file on Windows.
        # Descendant pytest processes retain shared leases until they really exit.
        try:
            with resource_lock(run_lock):
                pass
            shutil.rmtree(_TMP_DIR)
        except (OSError, RuntimeError) as exc:
            logger.warning("Run temp retained because cleanup could not safely finish: %s", exc)
    else:
        _log(f"Run temp retained for diagnosis: {_TMP_DIR}")
    return code


def entrypoint() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] in {"inspect", "init-profile", "refresh-profile"}:
        with resource_lock(_OWNERSHIP_DIR / "test-client.lock"):
            _prepared_environment_path().unlink(missing_ok=True)
            return main()
    args = _build_parser().parse_args(argv[1:] if argv and argv[0] == "run" else argv)
    try:
        if args.isolated_run:
            return _run_isolated(args)
        # Synchronize the test venv before relaunching whenever it is missing or out of date with uv.lock.
        with resource_lock(_OWNERSHIP_DIR / "test-client.lock"):
            if not _venv_python(VENV).is_file():
                ensure_venv()
            else:
                try:
                    _verify_prepared_environment()
                except RuntimeError:
                    ensure_venv()
        _relaunch_if_needed()
        with resource_lock(_OWNERSHIP_DIR / "test-client.lock"):
            _prepared_environment_path().unlink(missing_ok=True)
            return main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        _log(f"[ERROR] {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(entrypoint())
