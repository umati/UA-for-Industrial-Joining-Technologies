#!/usr/bin/env python3
"""
run_all_tests.py — Per-project test runner for IJT Console Client.

Architecture: Two-phase execution
  Phase 1 — static / quality analysis + unit tests (no OPC UA server required).
  Phase 2 — live integration tests (OPC UA server auto-started or must be reachable).

Usage:
  python run_all_tests.py                    # full run (Phase 1 + Phase 2)
  python run_all_tests.py --phase1           # unit / static only
  python run_all_tests.py --phase2           # live tests only
  python run_all_tests.py --opcua-security --opcua-security-target console-client-opcua-security-windows
  python run_all_tests.py --junit-xml=PATH   # write JUnit XML to PATH
  python run_all_tests.py --help

Environment variables:
  OPCUA_SERVER_URL      Override server URL (default: opc.tcp://localhost:40461)
  OPCUA_SIMULATOR_EXE   Path to opcua_ijt_demo_application(.exe)
  IJT_OPCUA_SECURITY_TARGET
                         OPC UA security target: console-client-opcua-security-windows | console-client-opcua-security-linux
  IJT_OPCUA_SECURITY_SUT
                         OPC UA security SUT: windows | linux
  IJT_CONSOLE_OPCUA_SECURITY_TIMEOUT
                          Wall-clock budget (seconds) for the full Console
                          OPC UA security pytest invocation. Default 1200s
                          covers the ~33 parametrised cases (5 tests × 6
                          policy/mode cells + 3 standalone) each performing a
                          full OPC UA handshake against the local simulator.
                          The legacy 240s budget was insufficient on cold
                          CI runners and caused spurious TIMEOUT failures.
  IJT_PRESERVE_TEST_ARTIFACTS=1
                         Preserve generated test artifacts and skip runner cleanup
  SKIP_VENV_INSTALL     Set to "1" to skip pip install (for CI where deps are pre-installed)
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from xml.parsers import expat

# Suppress __pycache__ / .pyc generation for this process and all child processes.
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.dont_write_bytecode = True

for _parent in Path(__file__).resolve().parents:
    if (_parent / "scripts" / "tool_bootstrap.py").is_file():
        sys.path.insert(0, str(_parent / "scripts"))
        break
from tool_bootstrap import ensure_uv, import_simulator_extract

# Ensure stdout/stderr use UTF-8 on Windows (cp1252 can't encode box-drawing chars)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

# ---------------------------------------------------------------------------
# Repo-root bootstrap — try to import shared utilities; fall back gracefully.
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[3]

# ---------------------------------------------------------------------------
# Key paths
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent


def _int_env(name: str, default: int) -> int:
    """Read a positive integer from the environment, falling back on parse errors."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value > 0 else default


# Wall-clock budget for the full Console OPC UA security pytest invocation.
# The legacy 240 s default was hard-coded inline and proved too tight on cold
# CI runners (33 parametrised live cases × full OPC UA handshake). Override
# via IJT_CONSOLE_OPCUA_SECURITY_TIMEOUT when investigating perf regressions.
_OPCUA_SECURITY_TIMEOUT_SEC = _int_env("IJT_CONSOLE_OPCUA_SECURITY_TIMEOUT", 1200)


_IS_CI = bool(os.getenv("CI"))
_IS_DOCKER = os.getenv("IS_DOCKER") == "true"
_IS_GITHUB_ACTIONS = os.getenv("GITHUB_ACTIONS") == "true"
_ENV_IS_PRE_ISOLATED = _IS_DOCKER or _IS_GITHUB_ACTIONS


def _target_venv_dir() -> Path:
    if _IS_CI and not _ENV_IS_PRE_ISOLATED:
        return _HERE / ".venv_ci"
    return _HERE / ".venv_test"


# .venv_test is the normal test-runner venv (requirements.txt + requirements-dev.txt).
# .venv_ci mirrors CI locally when the root runner passes CI=1 via --ci-mode.
# .venv is the runtime-only venv created by setup_client.py — kept separate so
# running tests never alters the launch environment and vice versa.
_VENV = _target_venv_dir()
_UV_LOCK = _HERE / "uv.lock"
_PYPROJECT = _HERE / "pyproject.toml"
_BANDIT_CONFIG = _REPO_ROOT / "pyproject.toml"
_TESTS_DIR = _HERE / "tests"
_TESTS_UNIT = _TESTS_DIR / "unit"
_TESTS_LIVE = _TESTS_DIR / "live"
_RESULTS_DIR = _HERE / "test-results"
_DEFAULT_JUNIT = _RESULTS_DIR / "pytest-unit.xml"
_TMP_DIR = _HERE / "tmp"
# The OPC UA server port this client connects to.  Defined once here so every
# reference below derives from it — change the port in one place only.
_OPCUA_SERVER_PORT = 40461

_DEFAULT_SERVER_URL = f"opc.tcp://localhost:{_OPCUA_SERVER_PORT}"
_MIN_PYTHON = (3, 14)
_OPCUA_SECURITY_TARGETS = {
    "console-client-opcua-security-windows": ("windows", 40477),
    "console-client-opcua-security-linux": ("linux", 40478),
}

_WELL_KNOWN_SIMULATOR_PATHS = [
    # Windows native binary (checked first on Windows)
    _REPO_ROOT / "OPC_UA_Servers" / "Release2" / "OPC_UA_IJT_Server_Simulator" / "opcua_ijt_demo_application.exe",
    # Linux / WSL binary
    _REPO_ROOT / "OPC_UA_Servers" / "Release2" / "OPC_UA_IJT_Server_Simulator_Linux" / "opcua_ijt_demo_application",
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_port_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name, "").strip().lower()
    return val in ("1", "true", "yes", "on") if val else default


def _preserve_test_artifacts() -> bool:
    return _env_bool("IJT_PRESERVE_TEST_ARTIFACTS")


def _configure_run_workspace() -> None:
    """Give each runner invocation its own reports and temporary files."""
    global _RESULTS_DIR, _DEFAULT_JUNIT, _TMP_DIR
    run_id = uuid.uuid4().hex
    _RESULTS_DIR = _HERE / "test-results" / "runs" / run_id
    _DEFAULT_JUNIT = _RESULTS_DIR / "pytest-unit.xml"
    _TMP_DIR = _HERE / "tmp" / "runs" / run_id
    os.environ["IJT_CONSOLE_RUN_TMP"] = str(_TMP_DIR)


def _prepare_tmp_dir() -> None:
    """Reset runner-managed tmp workspace and recreate tmp/pytest/."""
    _TMP_DIR.mkdir(parents=True, exist_ok=True)
    if _preserve_test_artifacts():
        (_TMP_DIR / "pytest").mkdir(parents=True, exist_ok=True)
        return

    for child in _TMP_DIR.iterdir():
        name = child.name
        managed = name in {"pytest", "pip-audit-cache", "pip-cache", "ruff-cache"} or name.startswith(
            "server_instance_"
        )
        if not managed:
            continue
        with contextlib.suppress(OSError):
            if child.is_dir():
                _force_rmtree(child)
            else:
                child.unlink(missing_ok=True)
    pytest_tmp = _TMP_DIR / "pytest"
    pytest_tmp.mkdir(parents=True, exist_ok=True)


def _parse_server_url(url: str) -> tuple[str, int]:
    stripped = url.removeprefix("opc.tcp://")
    if ":" in stripped:
        host_part, port_part = stripped.rsplit(":", 1)
        return host_part, int(port_part.split("/")[0])
    return stripped, _OPCUA_SERVER_PORT


# ---------------------------------------------------------------------------
# Colour / logging helpers
# ---------------------------------------------------------------------------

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
# Venv management
# ---------------------------------------------------------------------------


def _venv_python(venv: Path) -> Path:
    """Return the Python interpreter path inside *venv*."""
    if sys.platform == "win32":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _venv_pip(venv: Path) -> Path:
    """Return the pip path inside *venv*."""
    if sys.platform == "win32":
        return venv / "Scripts" / "pip.exe"
    return venv / "bin" / "pip"


def _inside_venv() -> bool:
    """Return True if the current interpreter is already inside *_VENV*.

    Uses ``sys.prefix`` rather than ``sys.executable`` because on Linux the
    venv's ``bin/python`` is a symlink to the underlying interpreter (e.g.
    ``/opt/hostedtoolcache/Python/.../bin/python``). ``Path.resolve()`` on
    ``sys.executable`` follows that symlink and escapes the venv, which
    caused an infinite re-launch loop in the Console OPC UA security Linux job.
    ``sys.prefix`` is set by the Python interpreter to the venv root when
    running under a venv, regardless of symlinks, so it is the safe anchor.
    """
    try:
        return Path(sys.prefix).resolve() == _VENV.resolve()
    except (OSError, RuntimeError):
        return str(Path(sys.prefix)) == str(_VENV)


def _sync_environment() -> None:
    """Synchronize virtual environment dependencies using uv."""
    if _env_bool("SKIP_VENV_INSTALL"):
        _log("  Skipping uv sync (SKIP_VENV_INSTALL=1)")
        return
    uv = ensure_uv(_HERE)
    env = os.environ.copy()
    env["UV_PROJECT_ENVIRONMENT"] = str(_VENV.resolve())
    _log(f"  Synchronizing {_VENV.name} with uv (group dev)...")
    subprocess.check_call(
        [uv, "sync", "--locked", "--group", "dev"],
        cwd=str(_HERE),
        env=env,
    )


# Legacy venv directory names predating the .venv / .venv_test / .venv_ci convention.
_STALE_VENV_NAMES: tuple[str, ...] = ("venv", "venv_test", "env", "ENV", ".venv_backup")


def _remove_stale_venvs() -> None:
    """Delete obsolete virtual-environment directories from the project root.

    Runs at startup so that users who pull fresh code are not left with
    orphaned, potentially-conflicting environments.
    Canonical dirs (``.venv`` runtime, ``.venv_test`` tests, and ``.venv_ci``
    local CI-mode) are never touched.
    Legacy aliases (for example ``.venv_wsl``) are also preserved.
    """
    if _preserve_test_artifacts():
        return

    for name in _STALE_VENV_NAMES:
        stale = _HERE / name
        if stale.is_dir():
            _log(f"[cleanup] Removing stale virtual environment: {stale}")
            shutil.rmtree(stale, ignore_errors=True)


def _relaunch_under_venv() -> None:
    """Re-exec this script under the venv Python if not already there."""
    _remove_stale_venvs()
    _sync_environment()
    _ensure_precommit_hooks()
    venv_py = str(_venv_python(_VENV))
    _log(f"  Re-launching under venv Python: {venv_py}")
    # subprocess.run() + sys.exit() instead of os.execv():
    # On Windows, os.execv uses P_OVERLAY (CreateProcess + ExitProcess), creating a
    # grandchild that inherits stdout/stderr pipe write-handles. Any parent using
    # Popen(stdout=PIPE).communicate() then blocks forever because the grandchild
    # keeps those handles open. subprocess.run() keeps the current process alive until
    # the child finishes, so pipe handles close in the correct order on all platforms.
    script_path = str(Path(__file__).resolve())
    result = subprocess.run([venv_py, script_path, *sys.argv[1:]], check=False, cwd=str(_HERE))
    sys.exit(result.returncode)


def _ensure_precommit_hooks() -> None:
    """Install pre-commit hooks into .git/hooks/ if not already present."""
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
    _log("  Installing pre-commit hooks …")
    subprocess.check_call(
        [str(_venv_python(_VENV)), "-m", "pre_commit", "install", "--install-hooks"],
        cwd=str(git_root),
    )


# ---------------------------------------------------------------------------
# Tool detection helpers
# ---------------------------------------------------------------------------


def _tool_available(module_name: str) -> bool:
    """Check if a Python module is importable in the current interpreter."""
    result = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        check=False,
        capture_output=True,
    )
    return result.returncode == 0


def _binary_available(name: str) -> bool:
    """Return True if *name* is found on PATH."""
    return shutil.which(name) is not None


# ---------------------------------------------------------------------------
# Server auto-launch
# ---------------------------------------------------------------------------


_server_tmp_dir: Path | None = None  # set by _launch_simulator_on_port; cleared in finally


def _simulator_base_dir() -> Path:
    """Return a short base directory for Windows MAX_PATH-safe simulator copies."""
    override = os.environ.get("IJT_SIMULATOR_TMP_DIR", "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        return Path(tempfile.gettempdir())
    return _TMP_DIR


def _simulator_tmp_dir(port: int) -> Path:
    """Return a short runner-managed simulator copy path for Windows MAX_PATH safety."""
    run_tag = _TMP_DIR.name[:8] if _TMP_DIR.parent.name == "runs" else str(os.getpid())
    suffix = f"_ijt_con_sim_{port}_{run_tag}"
    if _preserve_test_artifacts():
        suffix = f"{suffix}_{int(time.time())}"
    return _simulator_base_dir() / suffix


def _launch_simulator_on_port(port: int, exe: str) -> subprocess.Popen | None:
    """Copy the binary dir to a temp location, patch the port config, and launch.

    Stores the temp dir in the module-global ``_server_tmp_dir`` so the caller
    can remove it on passing runs or retain it on failure/preservation.
    Returns the Popen handle on success, None on failure (temp dir and log are
    preserved on failure for investigation).
    """
    global _server_tmp_dir

    exe_path = Path(exe)
    if not exe_path.exists():
        _log(f"  [server] Binary not found: {exe}")
        return None

    src_dir = exe_path.parent
    tmp_dir = _simulator_tmp_dir(port)
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    sim_log = _RESULTS_DIR / f"simulator-{port}.log"
    _log(f"  [server] Launching simulator on port {port} (copied to {tmp_dir})")
    try:
        if tmp_dir.exists():
            _force_rmtree(tmp_dir)
        shutil.copytree(src_dir, tmp_dir)
    except OSError as exc:
        _log(f"  [server] Failed to copy binary dir: {exc}")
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
            _server_tmp_dir = tmp_dir
            return None

    try:
        with sim_log.open("w", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(
                [str(tmp_dir / exe_path.name)],
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                cwd=str(tmp_dir),
            )
    except OSError as exc:
        _log(f"  [server] Failed to launch binary: {exc}")
        _server_tmp_dir = tmp_dir
        return None

    _server_tmp_dir = tmp_dir
    for _ in range(30):
        if _is_port_reachable("localhost", port):
            _log(f"  [server] Ready on port {port}")
            os.environ["OPCUA_SERVER_URL"] = f"opc.tcp://localhost:{port}"
            return proc
        if proc.poll() is not None:
            _log(f"  [server] Simulator exited early with code {proc.returncode} (log: {sim_log})")
            break
        time.sleep(1)

    if proc.poll() is None:
        _log(f"  [server] Timed out waiting for simulator — terminating (log: {sim_log})")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    return None


def _ensure_server(port: int = _OPCUA_SERVER_PORT) -> subprocess.Popen | None:
    """Start OPC UA server if not already running. Returns Popen handle or None.

    If OPCUA_SERVER_URL is already set the caller manages the server — skip auto-launch.
    If the binary is found and started, os.environ["OPCUA_SERVER_URL"] is updated to
    the client's port so that live tests can locate it.
    """
    if os.environ.get("OPCUA_SERVER_URL"):
        _log("  [server] OPCUA_SERVER_URL already set — skipping auto-launch")
        return None
    if _is_port_reachable("localhost", port):
        _log(f"  [server] Already running on port {port}")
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
        self.note: str = ""
        self.duration: float = 0.0

    def print_line(self) -> None:
        width = 44
        dots = "." * max(0, width - len(self.label))
        if self.skipped:
            status = _c(_ANSI_YELLOW, "SKIP")
        elif self.warn:
            status = _c(_ANSI_YELLOW, "WARN")
        elif self.ok:
            status = _c(_ANSI_GREEN, "PASS")
        else:
            status = _c(_ANSI_RED, "FAIL")
        suffix = f"  ({self.note})" if self.note else ""
        _log(f"  {self.label} {dots} {status} ({self.duration:.1f}s){suffix}")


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

        with contextlib.suppress(ProcessLookupError):
            os.killpg(os.getpgid(pid), signal.SIGKILL)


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
    deadlock where grandchild processes (e.g. semgrep workers) keep inherited
    pipe handles open after the parent exits, causing communicate() to block
    indefinitely.

    Default timeout is 300s — prevents network tools (pip_audit, semgrep) from
    hanging indefinitely on SSL/network issues.
    """
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    # Explicit typed branches per platform: subprocess.Popen overloads do not
    # accept a splatted dict[str, object] under mypy, so we call Popen directly
    # with the keyword that applies to this platform. On POSIX the child is
    # placed in its own session so killpg can reach the whole tree on timeout.
    try:
        if sys.platform == "win32":
            proc_cm = subprocess.Popen(
                [str(c) for c in cmd],
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
        else:
            proc_cm = subprocess.Popen(
                [str(c) for c in cmd],
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                start_new_session=True,
            )
        with proc_cm as proc:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
                return proc.returncode, (stdout or "") + (stderr or "")
            except subprocess.TimeoutExpired:
                _kill_proc_tree(proc.pid)
                with contextlib.suppress(OSError, ProcessLookupError):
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
# Phase 1 steps — static / quality / unit tests
# ---------------------------------------------------------------------------


def _step_ruff_lint() -> _StepResult:
    """Run ruff linter; write JSON report to test-results/ruff.json."""
    result = _StepResult("[PHASE 1] ruff lint")
    t0 = time.monotonic()
    if not _tool_available("ruff"):
        result.skipped = True
        result.note = "not installed  (pip install ruff)"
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
    """Check ruff formatting; style diffs fail the suite (ruff format is deterministic with py313)."""
    result = _StepResult("[PHASE 1] ruff format check")
    t0 = time.monotonic()
    if not _tool_available("ruff"):
        result.skipped = True
        result.note = "not installed"
        result.duration = time.monotonic() - t0
        return result
    rc, output = _run(
        [sys.executable, "-m", "ruff", "format", "--check", ".", "--cache-dir", str(_TMP_DIR / "ruff-cache")]
    )
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    if rc != 0:
        result.note = "style diffs found — run: ruff format ."
        _log(output)
    return result


def _step_mypy() -> _StepResult:
    """Run mypy type-checker; skip if mypy not installed."""
    result = _StepResult("[PHASE 1] mypy")
    t0 = time.monotonic()
    if not _tool_available("mypy"):
        result.skipped = True
        result.note = "not installed  (pip install mypy)"
        result.duration = time.monotonic() - t0
        return result
    # Avoid scanning repo root directly: transient lock dirs such as
    # pytest-cache-files-* can be unreadable on Windows and break os.listdir.
    sources: list[str] = [str(p) for p in _HERE.glob("*.py")]
    if _TESTS_DIR.exists():
        sources.append(str(_TESTS_DIR))
    rc, output = _run(
        [
            sys.executable,
            "-m",
            "mypy",
            *sources,
            "--ignore-missing-imports",
            "--no-error-summary",
            "--disable-error-code",
            "annotation-unchecked",
            "--cache-dir",
            str(_TMP_DIR / "mypy-cache"),
            "--exclude",
            r"(\.venv|pytest-cache-files-.*)",
        ]
    )
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    if not result.ok:
        _log(output)
    return result


def _step_bandit() -> _StepResult:
    """Run bandit security linter; write JSON report to test-results/bandit.json."""
    result = _StepResult("[PHASE 1] bandit")
    t0 = time.monotonic()
    if not _tool_available("bandit"):
        result.skipped = True
        result.note = "not installed  (pip install bandit)"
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
    if not _tool_available("pip_audit"):
        result.skipped = True
        result.note = "not installed  (pip install pip-audit)"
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
        low = output.lower()
        network_markers = (
            "httpsconnectionpool(",
            "max retries exceeded",
            "failed to establish a new connection",
            "ssl:",
            "certificate verify failed",
            "connectionerror",
            "newconnectionerror",
            "[timeout]",
        )
        if any(marker in low for marker in network_markers):
            result.ok = True
            result.skipped = True
            result.note = "network unavailable for pip-audit (security check skipped)"
        else:
            result.ok = rc == 0
            if not result.ok:
                result.note = "CVEs found — see test-results/pip-audit.json"
                _log(output)
    return result


def _step_detect_secrets() -> _StepResult:
    """Scan for leaked secrets with detect-secrets; skip if not installed or git absent."""
    result = _StepResult("[PHASE 1] detect-secrets")
    t0 = time.monotonic()
    if not _binary_available("git"):
        result.skipped = True
        result.ok = True
        result.note = "git not in PATH (detect-secrets scan skipped)"
        result.duration = time.monotonic() - t0
        return result
    has_bin = _binary_available("detect-secrets")
    has_mod = _tool_available("detect_secrets")
    if not has_bin and not has_mod:
        result.skipped = True
        result.note = "not installed  (pip install detect-secrets)"
        result.duration = time.monotonic() - t0
        return result
    cmd = ["detect-secrets", "scan", "."] if has_bin else [sys.executable, "-m", "detect_secrets", "scan", "."]
    baseline = _HERE / ".secrets.baseline"
    if baseline.exists():
        cmd += ["--baseline", str(baseline)]
    rc, output = _run(cmd)
    result.duration = time.monotonic() - t0
    if rc != 0 and (
        "PermissionError: [WinError 5]" in output
        or "FileNotFoundError" in output
        or "WinError 2" in output
        or "git failed" in output
    ):
        result.skipped = True
        result.ok = True
        result.note = "detect-secrets scan unavailable on this host"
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


def _step_unit_tests(junit_xml: str | None, verbose: bool = False) -> _StepResult:
    """Run pytest over tests/unit/ with coverage; uses tests/ if unit/ absent."""
    result = _StepResult("[PHASE 1] pytest unit")
    t0 = time.monotonic()

    test_dir = _TESTS_UNIT if _TESTS_UNIT.exists() else _TESTS_DIR
    if not test_dir.exists():
        result.skipped = True
        result.note = "no tests/ directory found"
        result.duration = time.monotonic() - t0
        return result

    unit_xml = junit_xml or str(_DEFAULT_JUNIT)
    verbosity = "-v" if verbose else "-q"
    cmd: list[str] = [
        sys.executable,
        "-m",
        "pytest",
        str(test_dir),
        verbosity,
        "--tb=short",
        f"--junitxml={unit_xml}",
    ]
    if _tool_available("pytest_cov"):
        cmd += [
            "--cov=.",
            f"--cov-report=xml:{_RESULTS_DIR / 'coverage.xml'}",
            f"--cov-report=html:{_RESULTS_DIR / 'htmlcov'}",
            "--cov-report=term-missing",
            # fail_under threshold is in [tool.coverage.report] in pyproject.toml
        ]
    rc, output = _run(cmd, extra_env={"COVERAGE_FILE": str(_RESULTS_DIR / ".coverage-unit")})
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
    if not _binary_available("semgrep"):
        result.skipped = True
        result.note = "Install: pip install semgrep"
        result.duration = time.monotonic() - t0
        return result
    if not _is_https_reachable("semgrep.dev"):
        result.warn = True
        result.note = "semgrep produced no output (rc=N/A) — network/TLS unavailable (preflight)"
        result.duration = time.monotonic() - t0
        return result
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    rc, output = _run(
        [
            "semgrep",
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
    """Run pyright type checker; always advisory — never blocks the run."""
    result = _StepResult("[PHASE 1] pyright (AI types)")
    t0 = time.monotonic()
    has_bin = _binary_available("pyright")
    has_mod = _tool_available("pyright")
    if not has_bin and not has_mod:
        result.skipped = True
        result.note = "Install: pip install pyright"
        result.duration = time.monotonic() - t0
        return result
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
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True, cwd=str(_HERE))
    result.duration = time.monotonic() - t0
    (_RESULTS_DIR / "pyright.json").write_text(proc.stdout or "{}", encoding="utf-8")
    if proc.stderr:
        (_RESULTS_DIR / "pyright.stderr.txt").write_text(proc.stderr, encoding="utf-8")
    try:
        if not (proc.stdout or "").strip():
            result.ok = True
            result.note = (
                "pyright advisory only: no JSON output"
                if proc.returncode != 0
                else "pyright advisory only: 0 type issues, 0 warnings"
            )
            return result
        data = json.loads(proc.stdout)
        summary = data.get("summary", {})
        errors = summary.get("errorCount", 0)
        warns = summary.get("warningCount", 0)
        result.ok = True
        if errors:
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
# Phase 2 steps — live integration tests
# ---------------------------------------------------------------------------


def _parse_nonneg_int_attr(attrs: dict[str, str], key: str, *, required: bool = False) -> int:
    """Parse a strictly non-negative decimal integer attribute from JUnit XML."""
    raw = attrs.get(key)
    if raw is None:
        if required:
            raise ValueError(f"missing required JUnit attribute: {key}")
        return 0
    stripped = raw.strip()
    if not stripped.isascii() or not stripped.isdigit():
        raise ValueError(f"invalid non-negative integer for JUnit attribute {key}: {raw!r}")
    return int(stripped)


@dataclass
class _JUnitSuiteNode:
    declared_tests: int | None
    declared_failures: int | None
    declared_errors: int | None
    declared_skipped: int | None
    children: list[_JUnitSuiteNode] = field(default_factory=list)
    direct_cases: int = 0
    direct_failures: int = 0
    direct_errors: int = 0
    direct_skipped: int = 0


def _parse_combined_skip_attrs(attrs: dict[str, str]) -> int | None:
    """Parse ``skipped``, ``skip``, and ``disabled`` attributes consistently."""
    present = [
        _parse_nonneg_int_attr(attrs, key, required=True) for key in ("skipped", "skip", "disabled") if key in attrs
    ]
    return sum(present) if present else None


def _reconcile_junit_suite_node(node: _JUnitSuiteNode) -> tuple[int, int, int, int]:
    """Recursively validate a ``<testsuite>`` (leaf or nested parent) against its children."""
    if node.children:
        child_totals = [_reconcile_junit_suite_node(child) for child in node.children]
        agg_tests = sum(c[0] for c in child_totals) + node.direct_cases
        agg_failures = sum(c[1] for c in child_totals) + node.direct_failures
        agg_errors = sum(c[2] for c in child_totals) + node.direct_errors
        agg_skipped = sum(c[3] for c in child_totals) + node.direct_skipped
        for label, declared, expected in (
            ("tests", node.declared_tests, agg_tests),
            ("failures", node.declared_failures, agg_failures),
            ("errors", node.declared_errors, agg_errors),
            ("skipped", node.declared_skipped, agg_skipped),
        ):
            if declared is not None and declared != expected:
                raise ValueError(f"parent <testsuite> {label}={declared} disagrees with child suites ({expected})")
        if agg_failures + agg_errors + agg_skipped > agg_tests:
            raise ValueError("parent <testsuite> outcome sum exceeds tests")
        return agg_tests, agg_failures, agg_errors, agg_skipped

    if node.declared_tests is None:
        raise ValueError("missing required JUnit attribute: tests")
    s_tests = node.declared_tests
    if node.direct_cases > 0 and node.direct_cases != s_tests:
        raise ValueError(f"<testsuite> tests={s_tests} disagrees with {node.direct_cases} <testcase> entries")
    s_failures = max(node.declared_failures or 0, node.direct_failures)
    s_errors = max(node.declared_errors or 0, node.direct_errors)
    s_skipped = max(node.declared_skipped or 0, node.direct_skipped)
    if s_failures + s_errors + s_skipped > s_tests:
        raise ValueError("inconsistent <testsuite> count totals")
    return s_tests, s_failures, s_errors, s_skipped


def _read_junit_counts(junit_path: Path) -> tuple[int, int] | None:
    """Return ``(passed, skipped)`` via strict XXE-safe XML parsing, or None if invalid.

    Rejects truncated/malformed XML, DTD/entity declarations, negative counts,
    inconsistent root/parent/child/testcase totals, empty ``<testsuites tests="N"/>``
    without ``<testsuite>`` children, and reports with failures or errors.
    """
    if not junit_path.is_file():
        return None
    try:
        content = junit_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if not content.strip():
        return None

    root_tag: str | None = None
    root_declared: dict[str, int] = {}
    top_suites: list[_JUnitSuiteNode] = []
    suite_stack: list[_JUnitSuiteNode] = []
    testcase_stack: list[dict[str, bool]] = []
    depth = 0

    def _forbid_dtd(*_args: object) -> None:
        raise ValueError("XML DTD/entity declarations are forbidden in JUnit reports")

    def _forbid_external_entity(*_args: object) -> int:
        raise ValueError("XML external entities are forbidden in JUnit reports")

    def _on_start(name: str, attrs: dict[str, str]) -> None:
        nonlocal root_tag, depth
        tag = name.rsplit("}", 1)[-1].lower()
        norm_attrs = {k.lower(): v for k, v in attrs.items()}
        if depth == 0:
            root_tag = tag
            if tag not in {"testsuite", "testsuites"}:
                raise ValueError(f"unexpected JUnit root element: {name!r}")
            if tag == "testsuites":
                for attr_name in ("tests", "failures", "errors"):
                    if attr_name in norm_attrs:
                        root_declared[attr_name] = _parse_nonneg_int_attr(norm_attrs, attr_name, required=True)
                root_skip = _parse_combined_skip_attrs(norm_attrs)
                if root_skip is not None:
                    root_declared["skipped"] = root_skip
                if "tests" in root_declared and (
                    root_declared.get("failures", 0) + root_declared.get("errors", 0) + root_declared.get("skipped", 0)
                    > root_declared["tests"]
                ):
                    raise ValueError("inconsistent <testsuites> count totals")
        if tag == "testsuite":
            node = _JUnitSuiteNode(
                declared_tests=_parse_nonneg_int_attr(norm_attrs, "tests", required=True)
                if "tests" in norm_attrs
                else None,
                declared_failures=_parse_nonneg_int_attr(norm_attrs, "failures", required=True)
                if "failures" in norm_attrs
                else None,
                declared_errors=_parse_nonneg_int_attr(norm_attrs, "errors", required=True)
                if "errors" in norm_attrs
                else None,
                declared_skipped=_parse_combined_skip_attrs(norm_attrs),
            )
            if suite_stack:
                suite_stack[-1].children.append(node)
            else:
                top_suites.append(node)
            suite_stack.append(node)
        elif tag == "testcase":
            if not suite_stack:
                raise ValueError("<testcase> found outside <testsuite>")
            suite_stack[-1].direct_cases += 1
            testcase_stack.append({"failed": False, "errored": False, "skipped": False})
        elif testcase_stack:
            if tag == "failure":
                testcase_stack[-1]["failed"] = True
            elif tag == "error":
                testcase_stack[-1]["errored"] = True
            elif tag == "skipped":
                testcase_stack[-1]["skipped"] = True
        depth += 1

    def _on_end(name: str) -> None:
        nonlocal depth
        depth -= 1
        tag = name.rsplit("}", 1)[-1].lower()
        if tag == "testcase" and testcase_stack:
            state = testcase_stack.pop()
            if suite_stack:
                if state["failed"]:
                    suite_stack[-1].direct_failures += 1
                elif state["errored"]:
                    suite_stack[-1].direct_errors += 1
                elif state["skipped"]:
                    suite_stack[-1].direct_skipped += 1
        elif tag == "testsuite" and suite_stack:
            suite_stack.pop()

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _forbid_dtd
    parser.EntityDeclHandler = _forbid_dtd
    parser.UnparsedEntityDeclHandler = _forbid_dtd
    parser.ExternalEntityRefHandler = _forbid_external_entity
    parser.StartElementHandler = _on_start
    parser.EndElementHandler = _on_end
    try:
        parser.Parse(content, True)
    except (expat.ExpatError, ValueError):
        return None

    if root_tag not in {"testsuite", "testsuites"}:
        return None

    if not top_suites:
        if root_tag == "testsuites":
            r_tests = root_declared.get("tests", 0)
            r_failures = root_declared.get("failures", 0)
            r_errors = root_declared.get("errors", 0)
            r_skipped = root_declared.get("skipped", 0)
            if r_tests > 0 or r_failures > 0 or r_errors > 0 or r_skipped > 0:
                return None
            return 0, 0
        return None

    try:
        reconciled = [_reconcile_junit_suite_node(suite) for suite in top_suites]
    except ValueError:
        return None
    total_tests = sum(r[0] for r in reconciled)
    total_failures = sum(r[1] for r in reconciled)
    total_errors = sum(r[2] for r in reconciled)
    total_skipped = sum(r[3] for r in reconciled)
    child_totals = {
        "tests": total_tests,
        "failures": total_failures,
        "errors": total_errors,
        "skipped": total_skipped,
    }
    for key, expected in root_declared.items():
        if child_totals[key] != expected:
            return None

    if total_errors > 0 or total_failures > 0:
        return None
    passed = total_tests - total_errors - total_failures - total_skipped
    return passed, total_skipped


def _step_live_tests(_junit_xml: str | None, verbose: bool = False) -> _StepResult:
    """Run pytest over tests/live/ (or -m live); requires a reachable OPC UA server."""
    result = _StepResult("[PHASE 2] pytest live")
    t0 = time.monotonic()

    server_url = os.environ.get("OPCUA_SERVER_URL", _DEFAULT_SERVER_URL)
    host, port = _parse_server_url(server_url)

    if not _is_port_reachable(host, port):
        result.ok = False
        result.note = f"server not reachable at {host}:{port}"
        result.duration = time.monotonic() - t0
        return result

    if _TESTS_LIVE.exists():
        test_target: list[str] = [str(_TESTS_LIVE)]
        # OPC UA Security tests live alongside other live tests but require
        # provisioned client/user certificates and therefore have a dedicated
        # `--opcua-security` runner step plus the `console-client-opcua-security`
        # CI suite. Exclude them here so the conformance live run never
        # contributes skipped-test noise just because security env vars are
        # absent. The dedicated step runs them separately with the right setup.
        extra_args: list[str] = ["-m", "not opcua_security"]
    elif _TESTS_DIR.exists():
        test_target = [str(_TESTS_DIR)]
        extra_args = ["-m", "live and not opcua_security"]
    else:
        result.ok = False
        result.note = "no live tests found"
        result.duration = time.monotonic() - t0
        return result

    live_xml_path = _RESULTS_DIR / "pytest-live.xml"
    live_xml_path.unlink(missing_ok=True)
    live_xml = str(live_xml_path)
    verbosity = "-v" if verbose else "-q"
    cmd: list[str] = [
        sys.executable,
        "-m",
        "pytest",
        *test_target,
        verbosity,
        "--tb=short",
        f"--junitxml={live_xml}",
        *extra_args,
    ]
    if _tool_available("pytest_cov"):
        cmd += [
            "--cov=.",
            f"--cov-report=xml:{_RESULTS_DIR / 'coverage-live.xml'}",
            "--cov-fail-under=0",  # coverage threshold is for unit tests only; live tests skip many paths
        ]
    rc, output = _run(cmd, extra_env={"COVERAGE_FILE": str(_RESULTS_DIR / ".coverage-live")})
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if any(token in stripped for token in ("passed", "failed", "error", "skipped", "deselected")):
            result.note = stripped.strip("= ").strip()
            break
    junit_counts = _read_junit_counts(live_xml_path)
    if result.ok:
        if junit_counts is None:
            result.ok = False
            result.note = f"missing or invalid live JUnit report ({live_xml_path.name})"
        else:
            passed_count, skipped_count = junit_counts
            if passed_count <= 0:
                result.ok = False
                result.note = f"no live tests passed ({passed_count} passed, {skipped_count} skipped)"
            elif not result.note:
                result.note = (
                    f"{passed_count} passed, {skipped_count} skipped" if skipped_count else f"{passed_count} passed"
                )
    if not result.ok:
        _log(output)
    return result


def _resolve_opcua_security_target(args: argparse.Namespace) -> tuple[str, str, int]:
    target = (args.opcua_security_target or os.environ.get("IJT_OPCUA_SECURITY_TARGET", "")).strip().lower()
    if not target:
        target = "console-client-opcua-security-windows"
    if target not in _OPCUA_SECURITY_TARGETS:
        raise ValueError(f"Unknown Console OPC UA security target: {target}")

    default_sut, default_port = _OPCUA_SECURITY_TARGETS[target]
    sut = (args.opcua_security_sut or os.environ.get("IJT_OPCUA_SECURITY_SUT") or default_sut).strip().lower()
    if sut not in {"windows", "linux"}:
        raise ValueError(f"Unsupported Console OPC UA security SUT: {sut}")

    port = default_port
    port_env = os.environ.get("OPCUA_SERVER_PORT")
    if port_env:
        port = int(port_env)
    return target, sut, port


def _step_opcua_security_tests(
    target: str, sut: str, port: int, verbose: bool = False, junit_xml: str | None = None
) -> _StepResult:
    """Run one Console OPC UA security target."""
    result = _StepResult(f"[OPC UA SECURITY] {target} ({sut})")
    t0 = time.monotonic()
    server_url = f"opc.tcp://localhost:{port}"
    matrix_xml_path = Path(junit_xml) if junit_xml else (_RESULTS_DIR / f"opcua-security-{target}.xml")
    matrix_xml_path.unlink(missing_ok=True)
    matrix_xml = str(matrix_xml_path)
    verbosity = "-v" if verbose else "-q"
    cmd: list[str] = [
        sys.executable,
        "-m",
        "pytest",
        str(_TESTS_LIVE / "test_opcua_security.py"),
        verbosity,
        "--tb=short",
        f"--junitxml={matrix_xml}",
        "-m",
        "opcua_security",
    ]
    if _tool_available("pytest_timeout"):
        cmd += ["--timeout=120"]

    rc, output = _run(
        cmd,
        extra_env={
            "COVERAGE_FILE": str(_RESULTS_DIR / ".coverage-security"),
            "IJT_AUTO_ACCEPT": "true",
            "IJT_PHASE1_ONLY": "false",
            "IJT_OPCUA_SECURITY_SUT": sut,
            "IJT_OPCUA_SECURITY_TARGET": target,
            "OPCUA_SERVER_PORT": str(port),
            "OPCUA_SERVER_URL": server_url,
            "OPCUA_CONNECT_RETRIES": "2",
            "OPCUA_CONNECT_DELAY_SEC": "0.5",
            "OPCUA_CONNECT_MAX_DELAY_SEC": "1.0",
        },
        timeout=_OPCUA_SECURITY_TIMEOUT_SEC,
        timeout_label=f"Console OPC UA security {target}",
    )
    result.duration = time.monotonic() - t0
    result.ok = rc == 0
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if any(token in stripped for token in ("passed", "failed", "error", "skipped", "deselected")):
            result.note = stripped.strip("= ").strip()
            break
    junit_counts = _read_junit_counts(matrix_xml_path)
    if result.ok:
        if junit_counts is None:
            result.ok = False
            result.note = f"missing or invalid OPC UA security JUnit report ({matrix_xml_path.name})"
        else:
            passed_count, skipped_count = junit_counts
            if passed_count <= 0:
                result.ok = False
                result.note = f"no OPC UA security tests passed ({passed_count} passed, {skipped_count} skipped)"
            elif not result.note:
                result.note = (
                    f"{passed_count} passed, {skipped_count} skipped" if skipped_count else f"{passed_count} passed"
                )
    if not result.ok or verbose:
        _log(output)
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="IJT Console Client — per-project test runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    group = p.add_mutually_exclusive_group()
    group.add_argument("--phase1", action="store_true", help="Unit / static tests only")
    group.add_argument("--phase2", action="store_true", help="Live tests only (server must be up)")
    group.add_argument(
        "--opcua-security",
        action="store_true",
        help="Run one Console OPC UA security target",
    )
    p.add_argument(
        "--opcua-security-target",
        choices=sorted(_OPCUA_SECURITY_TARGETS),
        help="OPC UA security target to run",
    )
    p.add_argument(
        "--opcua-security-sut",
        choices=["windows", "linux"],
        help="SUT override for --opcua-security; defaults from the selected target",
    )
    p.add_argument("--verbose", "-v", action="store_true", help="Verbose pytest output (-v flag)")
    p.add_argument(
        "--junit-xml",
        metavar="PATH",
        help=f"Write JUnit XML to PATH (default: {_DEFAULT_JUNIT})",
    )
    return p


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    """Entry point; returns 0 on success, 1 on any failure."""
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if not _inside_venv():
        _relaunch_under_venv()
        return 0

    _configure_run_workspace()
    preserve_artifacts = _preserve_test_artifacts()
    global _USE_COLOUR, _VERBOSE
    _USE_COLOUR = sys.stdout.isatty() and (os.name != "nt" or _enable_ansi_windows())
    _prepare_tmp_dir()

    args = _build_parser().parse_args()
    _VERBOSE = bool(args.verbose)
    junit_xml: str | None = args.junit_xml

    if junit_xml:
        Path(junit_xml).parent.mkdir(parents=True, exist_ok=True)

    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    _log(f"  Results: {_RESULTS_DIR}")

    run_opcua_security = args.opcua_security
    run_phase1 = not args.phase2 and not run_opcua_security
    run_phase2 = not args.phase1 and not run_opcua_security

    _banner("IJT Console Client — Test Suite")

    t_start = time.monotonic()
    results: list[_StepResult] = []
    server_proc: subprocess.Popen | None = None
    server_tmp: Path | None = None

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
            results.append(_step_unit_tests(junit_xml, verbose=args.verbose))
            results.append(_step_semgrep())
            results.append(_step_pyright())

        if run_phase2:
            _section("Phase 2: Live Tests")
            server_proc = _ensure_server()
            results.append(_step_live_tests(junit_xml, verbose=args.verbose))

        if run_opcua_security:
            _section("OPC UA Security")
            try:
                target, sut, port = _resolve_opcua_security_target(args)
            except ValueError as exc:
                failed_step = _StepResult("[OPC UA SECURITY] resolve target")
                failed_step.ok = False
                failed_step.note = str(exc)
                results.append(failed_step)
            else:
                results.append(_step_opcua_security_tests(target, sut, port, verbose=args.verbose, junit_xml=junit_xml))

    finally:
        global _server_tmp_dir
        server_tmp = _server_tmp_dir
        if server_proc is not None:
            _log("  [server] Stopping simulator …")
            server_proc.terminate()
            try:
                server_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server_proc.kill()
            # Clean up env var we set
            os.environ.pop("OPCUA_SERVER_URL", None)
        _server_tmp_dir = None

    elapsed = time.monotonic() - t_start

    _divider()
    for r in results:
        r.print_line()
    _divider()

    passed = sum(1 for r in results if r.ok and not r.skipped and not r.warn)
    warned = sum(1 for r in results if r.warn and not r.skipped)
    failed = sum(1 for r in results if not r.ok and not r.skipped and not r.warn)
    skipped = sum(1 for r in results if r.skipped)
    any_failed = failed > 0
    overall = _c(_ANSI_RED, "FAIL") if any_failed else _c(_ANSI_GREEN, "PASS")
    _log(
        f"  Result: {overall}  passed={passed}  warned={warned}  failed={failed}  skipped={skipped}  (elapsed: {elapsed:.1f}s)"
    )
    _log(_c(_ANSI_CYAN, "═" * 52))
    _log("")

    if not any_failed and not preserve_artifacts:
        for cleanup_dir in (_TMP_DIR, server_tmp):
            if cleanup_dir is None or not cleanup_dir.exists():
                continue
            try:
                _force_rmtree(cleanup_dir)
            except OSError as exc:
                _log(f"  [cleanup] Could not remove run workspace {cleanup_dir}: {exc}")
        _prune_old_run_results()
    return 1 if any_failed else 0


def _prune_old_run_results(keep: int = 20) -> None:
    """Keep the newest *keep* isolated run result directories to bound local disk usage."""
    runs_root = _HERE / "test-results" / "runs"
    if not runs_root.is_dir():
        return
    try:
        entries = sorted(
            (p for p in runs_root.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for stale in entries[keep:]:
        if stale.resolve() == _RESULTS_DIR.resolve():
            continue
        with contextlib.suppress(OSError):
            _force_rmtree(stale)


def _force_rmtree(path: Path) -> None:
    """Remove a directory tree, handling Windows read-only / locked files."""
    import stat as _stat

    def _on_exc(func, fpath, exc):
        try:
            os.chmod(fpath, _stat.S_IWRITE)
            func(fpath)
        except OSError:
            time.sleep(0.05)
            func(fpath)

    shutil.rmtree(path, onexc=_on_exc)


def _cleanup_caches(root: Path) -> None:
    """Remove cache/bytecode artifacts after run. Reports in test-results/ are preserved."""
    if _preserve_test_artifacts():
        return

    _SKIP = {"node_modules", ".git", ".state", "test-results", "tmp"}  # tmp is handled by _prepare_tmp_dir()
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
                    (Path(dirpath) / f).unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
