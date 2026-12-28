#!/usr/bin/env python3
"""
IJT Web Client — Cross-Platform Test Runner
============================================
Works on: Windows, Linux, macOS, Docker, WSL
Requires: Python 3.14+  (already installed for this project)
No PowerShell, no bash, no special shell required.

Usage:
  python run_all_tests.py        # auto-detects all optional stages — ONE command for everything
  python run_all_tests.py --list # print stages and exit

Optional stages activate automatically when available:
  Docker smoke  — if Docker daemon is running  (BuildKit build + compose-up + readiness + down)
  Live OPC UA   — if server reachable at OPCUA_TEST_ENDPOINT  (default: opc.tcp://localhost:40463)
  Playwright E2E — if WebSocket backend reachable at WS_TEST_URL (default: ws://localhost:8001)
  Private Envelope static checks — if the optional private module is checked out locally

Force flags (override auto-detection):
  --integration  force live OPC UA stage even if server unreachable
  --e2e          force Playwright E2E stage even if WS backend unreachable
  --all          force every optional stage
  --docker-only  run Docker in-image unit + production smoke (System Tests parity)
  --docker-unit-only  build --target test and run Python+JS unit inside the image
  --docker-smoke-only  production image compose smoke only
  --skip-docker  do not run Docker unit/smoke
  --python-opcua-only          root-runner target: direct OPC UA live tests
  --python-backend-only        root-runner target: WebSocket backend tests
  --python-lifecycle-only      root-runner target: WebSocket lifecycle tests
  --playwright-smoke-only      root-runner target: browser smoke tests
  --playwright-features-only   root-runner target: browser feature specs
  --playwright-regression-only root-runner target: browser regression spec
  --compatibility-smoke-only   Web Client Compatibility Smoke

Environment variables (all optional):
  OPCUA_TEST_ENDPOINT   default: opc.tcp://localhost:40463
  WS_TEST_URL           default: ws://localhost:8001
  UI_TEST_BASE_URL      default: http://127.0.0.1:3000
  IJT_PLAYWRIGHT_WORKERS
                         worker count passed to playwright.config.mjs
  IJT_PLAYWRIGHT_FEATURE_WORKERS
                         feature-suite Playwright worker count (default: 4 local, 1 in CI)
  IJT_PLAYWRIGHT_SHARD   "N/M" to run only shard N of M (passed to playwright
                         --shard=N/M); empty/unset disables sharding.  When set,
                         the JUnit output filename gets a "-shard-NofM" suffix
                         so multiple shards can co-exist in the same artifact.
  IJT_PLAYWRIGHT_FEATURE_TIMEOUT
                         feature-suite inner timeout in seconds (default: 600)
  IJT_VITEST_MAX_WORKERS
                         Cap vitest workers (also honored by vitest.config.mjs).
                         Root parallel Phase 1a sets a nested budget; standalone
                         defaults to half cores (max 8) in vitest.config.mjs.
  IJT_DOCKER_TIMEOUT    seconds to wait for Docker HTTP readiness (default: 90)
  IJT_DOCKER_BUILD_TIMEOUT
                         seconds to wait for Docker image build (default: 1200)
  IJT_PRIVATE_MODULES     auto|skip|require policy for optional private-module checks
                          (default: skip)
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import ipaddress
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse
from xml.parsers import expat

# Suppress __pycache__ / .pyc generation for this process and all child processes.
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.dont_write_bytecode = True

# Ensure stdout/stderr use UTF-8 on Windows (cp1252 can't encode box-drawing chars)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent
# Repo root is normally 3 levels above this runner (…/OPC_UA_Clients/Release2/
# IJT_Web_Client/run_all_tests.py → repo). Inside the Web Client Docker image
# the script lives at /app/run_all_tests.py with only 1 parent, so fall back
# to ROOT (the project dir); the Dockerfile already places pyproject.toml and uv.lock
# alongside the runner there.
_runner_parents = Path(__file__).resolve().parents
_REPO_ROOT = _runner_parents[3] if len(_runner_parents) > 3 else ROOT
_BANDIT_CONFIG = _REPO_ROOT / "pyproject.toml"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
_SHARED_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if not _SHARED_SCRIPTS_DIR.is_dir():
    _SHARED_SCRIPTS_DIR = ROOT / "scripts"
if str(_SHARED_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SHARED_SCRIPTS_DIR))

from ijt_live_readiness import COMPOSE_WAIT_TIMEOUT_WARM_SECONDS  # noqa: E402
from tool_bootstrap import (  # noqa: E402
    ensure_uv,
    import_simulator_extract,
    preparation_lock,
    running_in_docker,
)

from tests.python._live_server_readiness import (  # noqa: E402
    MAX_SIMULATOR_LAUNCH_ATTEMPTS,
    SIMULATOR_RETRY_TRIGGERS,
    extract_known_failure_signatures,
    wait_for_opcua_protocol_ready,
    wait_for_websocket_protocol_ready,
)

IS_WINDOWS = os.name == "nt"
IS_DOCKER = os.getenv("IS_DOCKER") == "true"
IS_CI = bool(os.getenv("CI"))
IS_GITHUB_ACTIONS = os.getenv("GITHUB_ACTIONS") == "true"
_ENV_IS_PRE_ISOLATED = IS_DOCKER or IS_GITHUB_ACTIONS


def _target_venv_dir() -> Path:
    # Real CI and Docker already provide an isolated Python. Local CI-mode uses
    # a separate test venv so global developer packages cannot affect results.
    if IS_CI and not _ENV_IS_PRE_ISOLATED:
        return ROOT / ".venv_ci"
    return ROOT / ".venv_test"


# .venv_test is the normal test-runner venv (requirements.txt + requirements-dev.txt).
# .venv_ci mirrors CI locally when the root runner passes CI=1 via --ci-mode.
# .venv is the runtime-only venv created by setup_project.py — kept separate so
# running tests never alters the launch environment and vice versa.
_VENV = _target_venv_dir()
_TMP_DIR = ROOT / "tmp"
_NPM_CACHE = _TMP_DIR / "npm-cache"
_PIP_CACHE = _TMP_DIR / "pip-cache"
_STATE_DIR = ROOT / ".state"
_TIMING_HISTORY = _STATE_DIR / "timing-history.jsonl"
_PYPROJECT = ROOT / "pyproject.toml"
_UV_LOCK = ROOT / "uv.lock"
_REQUIREMENTS = _PYPROJECT
_REQUIREMENTS_DEV = _PYPROJECT
_PYTHON_CONSTRAINTS = _PYPROJECT
_PYTHON_LOCK = _UV_LOCK

_NPM_INSTALL_FLAGS = ["--legacy-peer-deps", "--no-audit", "--no-fund"]
_NPM_AUDIT_TIMEOUT_SECONDS = 15
_NPM_AUDIT_MODE_ENV = "IJT_NPM_AUDIT_MODE"
_NPM_AUDIT_NETWORK_TOKENS = (
    "econnreset",
    "etimedout",
    "enotfound",
    "err_socket",
    "fetch failed",
    "network timeout at",
    "audit endpoint returned an error",
    "service unavailable",
    "request to https://registry.npmjs.org",
)
_PIP_AUDIT_MAX_ATTEMPTS = 2
_PIP_AUDIT_HTTP_TIMEOUT_SECONDS = 20
_PIP_AUDIT_PROCESS_TIMEOUT_SECONDS = 180 if IS_CI else 90
# Minimum smoke-import contract for focused live/browser targets. Keep this
# aligned with requirements.txt and requirements-dev.txt when target deps change.
_PYTHON_TARGET_REQUIRED_MODULES = (
    "pytest",
    "pytest_asyncio",
    "pytest_timeout",
    "asyncua",
    "websockets",
    "dotenv",
    "aiofiles",
    "pytz",
)
# Minimum local Playwright contract for focused browser targets. Keep this
# aligned with package.json/package-lock.json when Playwright deps change.
_PLAYWRIGHT_REQUIRED_PACKAGES = ("@playwright/test", "playwright")
_PLAYWRIGHT_REQUIRED_BINS = ("playwright",)
_OPTIONAL_PRIVATE_MODULE_CHOICES = ("auto", "skip", "require")
_OPTIONAL_PRIVATE_ENVELOPE_DIR = ROOT / "src" / "javascripts" / "views" / "envelope"
_OPTIONAL_PRIVATE_ENVELOPE_ENTRYPOINT = _OPTIONAL_PRIVATE_ENVELOPE_DIR / "ui" / "envelope-graphics.mjs"
_OPTIONAL_PRIVATE_ENVELOPE_PERFORMANCE_TEST = (
    _OPTIONAL_PRIVATE_ENVELOPE_DIR / "tests" / "unit" / "automatic-stepwise-performance.test.mjs"
)
_OPTIONAL_PRIVATE_ENVELOPE_PERFORMANCE_DATA = _OPTIONAL_PRIVATE_ENVELOPE_DIR / "data" / "itbp.json"
_OPTIONAL_PRIVATE_ENVELOPE_REQUIRED_PACKAGES = ("eslint", "stylelint", "vitest")
_OPTIONAL_PRIVATE_ENVELOPE_REQUIRED_BINS = ("eslint", "stylelint", "vitest")


def _path_from_env(name: str, default: Path) -> Path:
    value = os.getenv(name)
    if not value:
        return default
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


_RESULTS_DIR = _path_from_env("IJT_WEB_TEST_RESULTS_DIR", ROOT / "test-results")
_OPCUA_PRESTARTED_PORT_ENV = "IJT_OPCUA_PRESTARTED_PORT"
# Simulator launches are currently sequential; use scoped storage if workers become parallel.
_SIMULATOR_LAUNCH_NOTES: list[str] = []


# ---------------------------------------------------------------------------
# Venv bootstrap — ensure isolated Python environment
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
        stale = ROOT / name
        if stale.is_dir():
            print(f"[cleanup] Removing stale virtual environment: {stale}")
            shutil.rmtree(stale, ignore_errors=True)


def _inside_venv() -> bool:
    """Return True if the current interpreter lives inside _VENV."""
    try:
        return Path(sys.prefix).resolve() == _VENV.resolve()
    except (OSError, RuntimeError):
        return str(Path(sys.prefix)) == str(_VENV)


def _sync_environment(venv_dir: Path = _VENV) -> None:
    """Synchronize virtual environment dependencies using uv."""
    uv = ensure_uv(ROOT)
    env = os.environ.copy()
    env["UV_PROJECT_ENVIRONMENT"] = str(venv_dir.resolve())
    _info(f"Synchronizing {venv_dir.name} with uv (group dev)...")
    subprocess.check_call(
        [uv, "sync", "--locked", "--group", "dev"],
        cwd=str(ROOT),
        env=env,
    )


def _relaunch_under_venv() -> None:
    """Create or sync the selected test venv if needed, then re-exec this script inside it."""
    _remove_stale_venvs()
    _sync_environment(_VENV)
    venv_py_rel = Path("Scripts" if IS_WINDOWS else "bin") / ("python.exe" if IS_WINDOWS else "python")
    venv_py = str(_VENV / venv_py_rel)
    print(f"[bootstrap] Re-launching under venv Python: {venv_py}")
    # subprocess.run() + sys.exit() instead of os.execv():
    # On Windows, os.execv is implemented as P_OVERLAY (CreateProcess + ExitProcess),
    # which creates a new grandchild process and immediately exits the current one.
    # The grandchild INHERITS stdout/stderr pipe write-handles, so any parent using
    # Popen(stdout=PIPE) and communicate() blocks forever on stdout_thread.join()
    # because the grandchild keeps the handles open.
    # subprocess.run() keeps the current process alive until the child finishes,
    # ensuring pipe handles close in the correct order on all platforms.
    result = subprocess.run(
        [venv_py, str(Path(__file__).resolve()), *sys.argv[1:]],
        check=False,
        env={**os.environ, "_IJT_RELAUNCHED": "1", "SKIP_VENV_INSTALL": "1"},
        cwd=str(ROOT),
    )
    sys.exit(result.returncode)


# ---------------------------------------------------------------------------
# Colour helpers — ANSI on Linux/macOS/Win10+, plain text fallback
# ---------------------------------------------------------------------------
def _enable_ansi_windows() -> bool:
    """Enable virtual terminal processing on Windows 10+."""
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            return True
        return False
    except (AttributeError, OSError):  # fmt: skip
        return False


_USE_COLOUR = sys.stdout.isatty() and (not IS_WINDOWS or _enable_ansi_windows())


class _C:
    RESET = "\033[0m" if _USE_COLOUR else ""
    BOLD = "\033[1m" if _USE_COLOUR else ""
    DIM = "\033[2m" if _USE_COLOUR else ""
    GREEN = "\033[92m" if _USE_COLOUR else ""
    RED = "\033[91m" if _USE_COLOUR else ""
    YELLOW = "\033[93m" if _USE_COLOUR else ""
    CYAN = "\033[96m" if _USE_COLOUR else ""


def _ok(msg: str) -> None:
    print(f"{_C.GREEN}  [PASS]{_C.RESET} {msg}")


def _fail(msg: str) -> None:
    print(f"{_C.RED}  [FAIL]{_C.RESET} {msg}", file=sys.stderr)


def _info(msg: str) -> None:
    print(f"{_C.CYAN}  [INFO]{_C.RESET} {msg}")


def _warn(msg: str) -> None:
    print(f"{_C.YELLOW}  [WARN]{_C.RESET} {msg}")


def _skip(msg: str) -> None:
    print(f"{_C.DIM}  [SKIP]{_C.RESET} {msg}")


def _banner(title: str) -> None:
    line = "=" * 65
    print(f"\n{_C.BOLD}{_C.CYAN}{line}{_C.RESET}")
    print(f"{_C.BOLD}{_C.CYAN}  {title}{_C.RESET}")
    print(f"{_C.BOLD}{_C.CYAN}{line}{_C.RESET}")


# ---------------------------------------------------------------------------
# Subprocess helper
# ---------------------------------------------------------------------------


def _subprocess_env(env: dict | None = None) -> dict:
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    _NPM_CACHE.mkdir(parents=True, exist_ok=True)
    run_env.setdefault("npm_config_cache", str(_NPM_CACHE))
    run_env.setdefault("npm_config_update_notifier", "false")
    return run_env


def _compose_project_name() -> str:
    explicit = os.environ.get("COMPOSE_PROJECT_NAME")
    if explicit and explicit.strip():
        return explicit.strip()

    import hashlib

    digest = hashlib.sha256(str(ROOT).encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return f"ijt_web_client_{digest}"


def _npm_install_args(npm: str, *, project_root: Path | None = None) -> list[str]:
    """Return deterministic install args without rewriting a committed lockfile."""
    root = project_root or ROOT
    command = "ci" if (root / "package-lock.json").exists() else "install"
    return [npm, command, *_NPM_INSTALL_FLAGS]


def _node_package_path(package: str, *, project_root: Path | None = None) -> Path:
    root = project_root or ROOT
    if package.startswith("@"):
        scope, name = package.split("/", 1)
        return root / "node_modules" / scope / name
    return root / "node_modules" / package


def _node_bin_path(name: str, *, project_root: Path | None = None) -> Path | None:
    root = project_root or ROOT
    bin_dir = root / "node_modules" / ".bin"
    candidates = [f"{name}.cmd", f"{name}.exe", name] if IS_WINDOWS else [name]
    for candidate in candidates:
        path = bin_dir / candidate
        if path.exists():
            return path
    return None


def _node_executable_path() -> Path | None:
    candidates = ["node.exe", "node"] if IS_WINDOWS else ["node"]
    for candidate in candidates:
        path = shutil.which(candidate)
        if path:
            return Path(path)
    return None


def _missing_node_requirements(
    *,
    packages: tuple[str, ...] = (),
    bins: tuple[str, ...] = (),
    project_root: Path | None = None,
) -> list[str]:
    missing = [
        f"package:{package}"
        for package in packages
        if not _node_package_path(package, project_root=project_root).exists()
    ]
    missing.extend(f"bin:{name}" for name in bins if _node_bin_path(name, project_root=project_root) is None)
    return missing


_DOCKER_PROBE_DIAG = threading.local()
_DOCKER_PROBE_TIMEOUT_SECONDS = 20
_DOCKER_PROBE_ATTEMPTS = 3


def _summarize_subprocess_error(result: subprocess.CompletedProcess[str]) -> str:
    """Return a concise single-line error snippet from a failed subprocess."""
    for stream in (result.stderr, result.stdout):
        if not stream:
            continue
        for line in stream.splitlines():
            clean = line.strip()
            if clean:
                return clean[:200]
    return ""


def _probe_docker_engine_ostype(docker: str) -> tuple[str | None, str | None]:
    """Probe Docker daemon OSType with bounded retries and diagnostic capture."""
    last_diag: str | None = None
    for attempt in range(1, _DOCKER_PROBE_ATTEMPTS + 1):
        try:
            result = subprocess.run(
                [docker, "info", "--format", "{{.OSType}}"],
                capture_output=True,
                text=True,
                timeout=_DOCKER_PROBE_TIMEOUT_SECONDS,
                check=False,
            )
        except FileNotFoundError as exc:
            return None, f"docker executable not found: {exc}"
        except subprocess.TimeoutExpired:
            last_diag = (
                f"docker info timed out after {_DOCKER_PROBE_TIMEOUT_SECONDS}s "
                f"(attempt {attempt}/{_DOCKER_PROBE_ATTEMPTS})"
            )
        except OSError as exc:
            last_diag = f"docker info OS error: {exc}"
        else:
            if result.returncode != 0:
                snippet = _summarize_subprocess_error(result)
                last_diag = (
                    f"docker info exited {result.returncode}: {snippet}"
                    if snippet
                    else f"docker info exited {result.returncode}"
                )
            else:
                ostype = (result.stdout or "").strip().lower()
                if ostype:
                    return ostype, None
                last_diag = "docker info returned empty OSType"
        if attempt < _DOCKER_PROBE_ATTEMPTS:
            time.sleep(0.5 * attempt)
    return None, last_diag


def _docker_engine_ostype(docker: str) -> str | None:
    ostype, diag = _probe_docker_engine_ostype(docker)
    _DOCKER_PROBE_DIAG.ostype = diag
    return ostype


def _docker_linux_engine_skip_note(docker: str) -> str | None:
    _DOCKER_PROBE_DIAG.ostype = None
    ostype = _docker_engine_ostype(docker)
    if ostype == "linux":
        return None
    if ostype == "windows":
        return (
            "Docker is running Windows containers; switch Docker Desktop to "
            "Linux containers before running Docker smoke"
        )
    if ostype is not None:
        return f"Docker daemon reported unexpected OSType: {ostype!r}"
    diag = getattr(_DOCKER_PROBE_DIAG, "ostype", None)
    if diag:
        return f"Docker daemon OSType could not be determined ({diag})"
    return "Docker daemon OSType could not be determined"


def _node_tls_download_preflight(node: Path | None) -> str | None:
    """Return a clear failure note when Node cannot TLS-connect to Playwright CDN."""
    if node is None:
        return "local Node.js binary not found"
    script = (
        "const https=require('https');"
        "const req=https.request('https://cdn.playwright.dev/',{method:'HEAD',timeout:10000},res=>{"
        "res.resume();process.exit(0);"
        "});"
        "req.on('timeout',()=>{req.destroy(new Error('timeout'));});"
        "req.on('error',err=>{console.error(err.code||err.message);process.exit(1);});"
        "req.end();"
    )
    try:
        result = subprocess.run(
            [str(node), "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return "Node TLS preflight for Playwright CDN failed before browser download"
    if result.returncode == 0:
        return None
    stderr = (result.stderr or "").strip()
    if "UNABLE_TO_GET_ISSUER_CERT_LOCALLY" in stderr:
        return (
            "Node cannot validate Playwright CDN TLS (UNABLE_TO_GET_ISSUER_CERT_LOCALLY); "
            "configure NODE_EXTRA_CA_CERTS or npm cafile with the corporate CA before "
            "running Playwright browser installs"
        )
    return f"Node cannot reach Playwright CDN before browser download: {stderr or 'unknown error'}"


def _kill_proc_tree(pid: int) -> None:
    """Kill *pid* and all its descendants.

    On Windows, ``taskkill /F /T`` also forces child processes to release
    inherited pipe handles — preventing the communicate() deadlock where
    grandchild processes (e.g. semgrep workers) keep the parent's stdout pipe
    open after their parent has been killed, blocking the root runner's read.
    On Unix, SIGKILL is sent to the whole process group.
    """
    if IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        import signal

        with contextlib.suppress(ProcessLookupError):
            os.killpg(os.getpgid(pid), signal.SIGKILL)  # type: ignore[attr-defined]  # Unix only


def _run(
    cmd: list,
    *,
    cwd: Path = ROOT,
    label: str = "",
    env: dict | None = None,
    timeout: int | None = 300,
    timeout_message: str | None = None,
) -> int:
    display = label or " ".join(str(c) for c in cmd[:5])
    print(f"\n{_C.DIM}CMD: {display}{_C.RESET}", flush=True)
    try:
        with subprocess.Popen(
            [str(c) for c in cmd],
            cwd=str(cwd),
            env=_subprocess_env(env),
            stdin=subprocess.DEVNULL,
        ) as proc:
            try:
                proc.communicate(timeout=timeout)
                return proc.returncode
            except subprocess.TimeoutExpired:
                _kill_proc_tree(proc.pid)
                proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.communicate(timeout=5)
                message = timeout_message or f"[TIMEOUT] {display} exceeded {timeout}s"
                print(f"{_C.YELLOW}{message}{_C.RESET}")
                return -1
    except FileNotFoundError:
        print(f"{_C.YELLOW}[WARN] Command not found: {cmd[0]}{_C.RESET}")
        return 1


def _run_captured(
    cmd: list,
    *,
    cwd: Path = ROOT,
    label: str = "",
    env: dict | None = None,
    timeout: int | None = 300,
) -> tuple[int, str]:
    """Run *cmd* quietly and return (exit_code, combined_output)."""
    display = label or " ".join(str(c) for c in cmd[:5])
    print(f"\n{_C.DIM}CMD: {display}{_C.RESET}", flush=True)
    try:
        with subprocess.Popen(
            [str(c) for c in cmd],
            cwd=str(cwd),
            env=_subprocess_env(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            stdin=subprocess.DEVNULL,
        ) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
                return proc.returncode, (stdout or "") + (stderr or "")
            except subprocess.TimeoutExpired:
                _kill_proc_tree(proc.pid)
                proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    stdout, stderr = proc.communicate(timeout=5)
                return -1, f"[TIMEOUT] {display} exceeded {timeout}s"
    except FileNotFoundError:
        return 1, f"[WARN] Command not found: {cmd[0]}"


def _run_to_file(
    cmd: list,
    output_file: Path,
    *,
    cwd: Path = ROOT,
    label: str = "",
    env: dict | None = None,
    timeout: int | None = 300,
) -> int:
    """Run *cmd*, capture stdout to *output_file*, return exit code.

    Uses Popen so that on timeout the process tree is killed before returning,
    preventing orphaned children from holding inherited handles.
    """
    display = label or " ".join(str(c) for c in cmd[:5])
    print(f"\n{_C.DIM}CMD: {display} → {output_file.name}{_C.RESET}")
    output_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(output_file, "w", encoding="utf-8") as fh:
            with subprocess.Popen(
                [str(c) for c in cmd],
                cwd=str(cwd),
                env=_subprocess_env(env),
                stdout=fh,
                stdin=subprocess.DEVNULL,
            ) as proc:
                try:
                    proc.communicate(timeout=timeout)
                    return proc.returncode
                except subprocess.TimeoutExpired:
                    _kill_proc_tree(proc.pid)
                    proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.communicate(timeout=5)
                    print(f"{_C.YELLOW}[TIMEOUT] {display} exceeded {timeout}s{_C.RESET}")
                    return -1
    except FileNotFoundError:
        print(f"{_C.YELLOW}[WARN] Command not found: {cmd[0]}{_C.RESET}")
        return 1


def _py_module_available(mod: str) -> bool:
    """Return True if *mod* can be imported in the current interpreter."""
    return (
        subprocess.run(
            [sys.executable, "-c", f"import {mod}"],
            check=False,
            capture_output=True,
        ).returncode
        == 0
    )


def _missing_py_modules(python: Path, modules: tuple[str, ...]) -> list[str]:
    """Return required Python modules that cannot be imported by *python*."""
    if not modules:
        return []
    script = (
        "import importlib.util, sys\n"
        "missing = [m for m in sys.argv[1:] if importlib.util.find_spec(m) is None]\n"
        "print('\\n'.join(missing))\n"
        "raise SystemExit(1 if missing else 0)\n"
    )
    rc, output = _run_captured(
        [python, "-c", script, *modules],
        label="python dependency probe",
        timeout=30,
    )
    if rc == 0:
        return []
    missing = [line.strip() for line in output.splitlines() if line.strip()]
    return missing or list(modules)


def _cmd_available(cmd: str) -> bool:
    """Return True if *cmd* is found on PATH."""
    return shutil.which(cmd) is not None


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


def _looks_like_transient_network_failure(output: str) -> bool:
    lowered = output.lower()
    return any(
        token in lowered
        for token in (
            "readtimeout",
            "read timed out",
            "connecttimeout",
            "connect timeout",
            "sslerror",
            "tls",
            "certificate_verify_failed",
            "temporary failure in name resolution",
            "name or service not known",
            "newconnectionerror",
            "max retries exceeded",
            "connection reset",
            "connection aborted",
            "network is unreachable",
            "proxyerror",
            "timed out",
        )
    )


def _looks_like_docker_cli_lock_contention(output: str) -> bool:
    """True when Docker Desktop on Windows races contexts/meta/*.json."""
    lowered = output.lower().replace("/", "\\")
    return "being used by another process" in lowered and (
        "meta.json" in lowered or "contexts\\meta" in lowered or "failed to read metadata" in lowered
    )


def _run_docker_cli_with_retry(
    cmd: list,
    *,
    cwd: Path,
    label: str,
    env: dict | None = None,
    timeout: int | None = 300,
    attempts: int = 4,
) -> int:
    """Run a Docker CLI command; retry transient Windows context-file locks."""
    last_rc = 1
    for attempt in range(1, attempts + 1):
        attempt_label = label if attempt == 1 else f"{label} (retry {attempt}/{attempts})"
        rc, output = _run_captured(
            cmd,
            cwd=cwd,
            label=attempt_label,
            env=env,
            timeout=timeout,
        )
        if output:
            print(output, end="" if output.endswith("\n") else "\n")
        if rc == 0:
            return 0
        last_rc = rc
        if attempt < attempts and _looks_like_docker_cli_lock_contention(output):
            delay = min(2.0 * attempt, 8.0)
            _warn(f"Docker CLI lock contention on attempt {attempt}/{attempts}; retrying in {delay:.1f}s")
            time.sleep(delay)
            continue
        return rc
    return last_rc


def _npm_audit_mode() -> str:
    mode = os.getenv(_NPM_AUDIT_MODE_ENV, "strict").strip().lower()
    if mode not in {"strict", "offline"}:
        _warn(f"invalid {_NPM_AUDIT_MODE_ENV}={mode!r}; using strict mode")
        return "strict"
    return mode


def _npm_audit_network_failure(output: str) -> bool:
    lowered = output.lower()
    return any(token in lowered for token in _NPM_AUDIT_NETWORK_TOKENS)


def _npm_audit_counts(output: str) -> tuple[int, int]:
    try:
        payload = json.loads(output)
    except (TypeError, ValueError):
        return 0, 0
    vulnerabilities = payload.get("metadata", {}).get("vulnerabilities", {})
    return int(vulnerabilities.get("critical", 0)), int(vulnerabilities.get("high", 0))


def _npm_audit_outcome(rc: int, output: str) -> tuple[int, str]:
    critical, high = _npm_audit_counts(output)
    if critical > 0 or high > 0:
        return 1, f"npm audit: {critical} critical, {high} high"
    if rc == -1 or _npm_audit_network_failure(output):
        if _npm_audit_mode() == "offline":
            return 0, "npm audit registry unavailable (offline mode)"
        return 1, "npm audit registry unavailable (strict mode)"
    if rc != 0:
        return rc, f"npm audit tool error (exit {rc})"
    return 0, ""


def _requirements_hash() -> str:
    """Return a short hash of all requirements files combined."""
    import hashlib

    h = hashlib.sha256()
    for req in (_PYTHON_CONSTRAINTS, _PYTHON_LOCK, _REQUIREMENTS, _REQUIREMENTS_DEV):
        if req.exists():
            h.update(req.read_bytes())
    return h.hexdigest()[:16]


def _pip_constraint_args() -> list[str]:
    """Pin installs to this client's generated lock (falls back to the shared floors)."""
    for path in (_PYTHON_LOCK, _PYTHON_CONSTRAINTS):
        if path.exists():
            return ["-c", str(path)]
    return []


def _ensure_precommit_hooks() -> None:
    """Install pre-commit hooks into .git/hooks/ for local runs (best-effort)."""
    if IS_CI:
        return
    if not shutil.which("git"):
        return
    git_root = ROOT
    # Walk up to find .git directory (project may be nested in a monorepo)
    for parent in [ROOT] + list(ROOT.parents):
        if (parent / ".git").exists():
            git_root = parent
            break
    hook_path = git_root / ".git" / "hooks" / "pre-commit"
    if hook_path.exists():
        return  # already installed
    if not _py_module_available("pre_commit"):
        return  # pre-commit not installed — skip silently
    print("[bootstrap] Installing pre-commit hooks …")
    try:
        subprocess.run(
            [sys.executable, "-m", "pre_commit", "install", "--install-hooks"],
            cwd=str(git_root),
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[bootstrap] Note: pre-commit hook setup skipped ({exc})")


_STALE_PYTEST_TMP_CUTOFF_SECONDS = 6 * 60 * 60  # 6h: longer than any IJT suite


def _prepare_tmp_dir() -> None:
    """Reset runner-managed tmp workspace.

    Multiple IJT_Web_Client runner processes can run concurrently under the
    IJT root runner's Phase 2 (e.g. web-client-static and web-client-e2e in
    parallel), and each pytest process owns its own basetemp at
    ``tmp/pytest_session_<pid>/`` (see ``tests/conftest.py::pytest_configure``).
    That means another runner / pytest process may legitimately be using a
    ``pytest_session_*`` or ``pytest_auto_*`` directory at this very moment,
    so this function MUST NOT delete those unconditionally.

    Cleanup rules:

    * Tool caches and per-runner ``server_instance_*`` dirs: always safe to
      remove (this runner owns them for the duration of its own run).
    * ``pytest_session_*`` / ``pytest_auto_*``: only remove if older than
      ``_STALE_PYTEST_TMP_CUTOFF_SECONDS`` (leftover from interrupted runs).
      Live siblings keep their basetemps untouched. Same age-gated rule used
      by ``tests/conftest.py::_sessionfinish_cleanup``.
    * Legacy ``pytest`` / ``pytest_tmp`` shared names: removed unconditionally
      because the new ``pytest_configure`` no longer creates them, so any
      survivor is leftover from a pre-fix run with no live writer.
    """
    _TMP_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    active_basetemp: Path | None = None
    configured_basetemp = os.getenv("IJT_ACTIVE_PYTEST_BASETEMP")
    if configured_basetemp:
        with contextlib.suppress(OSError):
            active_basetemp = Path(configured_basetemp).resolve()
    for child in _TMP_DIR.iterdir():
        if active_basetemp is not None:
            with contextlib.suppress(OSError):
                if child.resolve() == active_basetemp:
                    continue
        name = child.name
        always_safe = name in {
            "pytest",
            "pytest_tmp",
            "pip-audit-cache",
            "pip-cache",
            "npm-cache",
            "ruff-cache",
        } or name.startswith("server_instance_")
        age_gated = name.startswith("pytest_session_") or name.startswith("pytest_auto_")
        if not (always_safe or age_gated):
            continue
        if age_gated:
            try:
                mtime = child.stat().st_mtime
            except OSError:
                continue
            if (now - mtime) < _STALE_PYTEST_TMP_CUTOFF_SECONDS:
                # Likely owned by a concurrent live pytest process — leave it.
                continue
        with contextlib.suppress(OSError):
            if child.is_dir():
                _force_rmtree(child)
            else:
                child.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Server / port helpers
# ---------------------------------------------------------------------------
def _port_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _find_free_port(start: int, end: int = 0) -> int:
    """Return the first TCP port in [start, start+200) that is not in use.

    Used by the Docker smoke stage to avoid binding ports that are already
    held by other test suites running in parallel (e.g. the WS backend on
    the default port 8001).  Falls back to *start* so the caller still gets
    a concrete port number even if all candidates are busy (compose up will
    then produce a clear port-conflict error rather than a silent hang).
    """
    search_end = end if end > start else start + 200
    for p in range(start, search_end):
        if not _port_open("127.0.0.1", p, timeout=0.2):
            return p
    return start  # fallback


def _parse_opcua_host_port(endpoint: str) -> tuple[str, int]:
    """Parse 'opc.tcp://host:port' → (host, port).

    The 'opc.tcp//' variant (missing colon) is a common copy-paste typo seen
    in config files and environment variables, so both forms are stripped.
    """
    clean = endpoint.replace("opc.tcp://", "").replace("opc.tcp//", "")
    if ":" in clean:
        host, port_str = clean.rsplit(":", 1)
        return host, int(port_str)
    return clean, 4840


def _parse_ws_host_port(url: str) -> tuple[str, int]:
    """Parse 'ws://host:port[/path]' or 'wss://host:port[/path]' → (host, port)."""
    clean = url.replace("wss://", "").replace("ws://", "").split("/")[0]
    if ":" in clean:
        host, port_str = clean.rsplit(":", 1)
        return host, int(port_str)
    return clean, 80  # ws default port when none specified


def _parse_http_port(url: str) -> int:
    parsed = urlparse(url)
    if parsed.port:
        return parsed.port
    return 443 if parsed.scheme == "https" else 80


def _wait_for_port(host: str, port: int, timeout: int = 30) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _port_open(host, port, timeout=1.0):
            return True
        time.sleep(1)
    return False


def _terminate_owned_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)


def _default_opcua_endpoint(port: int | None = None) -> str:
    return f"opc.tcp://localhost:{port or _opcua_server_port()}"


def _probe_opcua_protocol(endpoint: str, *, attempts: int | None = None) -> str | None:
    kwargs = {} if attempts is None else {"attempts": attempts}
    return wait_for_opcua_protocol_ready(endpoint, **kwargs)


def _host_ip_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _wildcard_or_localhost_for_probe(host: str) -> bool:
    host_ip = _host_ip_address(host)
    return host == "localhost" or bool(host_ip and host_ip.is_unspecified)


def _websocket_probe_url(host: str, port: int) -> str:
    ready_host = "127.0.0.1" if _wildcard_or_localhost_for_probe(host) else host
    return f"ws://{ready_host}:{port}"


def _websocket_probe_saw_closed_port(probe_error: str | None) -> bool:
    if probe_error is None:
        return False
    lowered = probe_error.lower()
    return any(
        marker in lowered
        for marker in (
            "connectionrefusederror",
            "connection refused",
            "connect call failed",
            "winerror 10061",
            "errno 111",
            "errno 61",
        )
    )


def _local_host(host: str) -> bool:
    host_ip = _host_ip_address(host)
    return host == "localhost" or bool(host_ip and (host_ip.is_loopback or host_ip.is_unspecified))


def _maybe_start_websocket_backend(
    python: Path,
    host: str,
    port: int,
    *,
    opcua_endpoint: str | None = None,
    log_name: str = "websocket-backend.log",
    runtime_resources_dir: Path | None = None,
) -> tuple[bool, bool, subprocess.Popen | None]:
    """Ensure the local WebSocket backend is listening for Playwright E2E."""
    endpoint = (
        opcua_endpoint or os.getenv("OPCUA_TEST_ENDPOINT") or os.getenv("OPCUA_SERVER_URL") or _default_opcua_endpoint()
    )
    probe_url = _websocket_probe_url(host, port)
    probe_error = wait_for_websocket_protocol_ready(probe_url, endpoint, attempts=1)
    if probe_error is None:
        return False, True, None
    if not _websocket_probe_saw_closed_port(probe_error):
        _warn(f"WebSocket backend port {port} is open but backend readiness failed: {probe_error}")
        return False, False, None
    if not _local_host(host):
        _warn(f"Cannot auto-start non-local WebSocket backend at {host}:{port}")
        return False, False, None
    if not (ROOT / "index.py").exists():
        _warn("index.py not found — cannot auto-start WebSocket backend")
        return False, False, None

    results_dir = _RESULTS_DIR
    results_dir.mkdir(parents=True, exist_ok=True)
    log_path = results_dir / log_name
    env = _subprocess_env({"WS_PORT": str(port)})
    if opcua_endpoint:
        env["OPCUA_TEST_ENDPOINT"] = opcua_endpoint
    if runtime_resources_dir is not None:
        from tests.test_infra.backend_manager import seed_runtime_resources

        seed_runtime_resources(runtime_resources_dir, endpoint)
        env["IJT_RUNTIME_RESOURCES_DIR"] = str(runtime_resources_dir)
    _info(f"Starting WebSocket backend for Playwright E2E on :{port}")
    with open(log_path, "w", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            [str(python), "index.py"],
            cwd=str(ROOT),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        exit_code = proc.poll()
        if exit_code is not None:
            _warn(f"WebSocket backend exited with code {exit_code} before readiness; see {log_path}")
            return True, False, None
        probe_error = wait_for_websocket_protocol_ready(probe_url, endpoint, attempts=1)
        if probe_error is None:
            _ok(f"WebSocket backend ready on :{port}")
            return True, True, proc
        if not _websocket_probe_saw_closed_port(probe_error):
            _warn(f"WebSocket backend port {port} is open but backend readiness failed: {probe_error}; see {log_path}")
            _stop_websocket_backend(proc)
            return True, False, None
        time.sleep(1)

    _warn(f"WebSocket backend did not open port {port}; see {log_path}")
    _stop_websocket_backend(proc)
    return True, False, None


def _stop_websocket_backend(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# Stage result
# ---------------------------------------------------------------------------
@dataclass
class StageResult:
    name: str
    rc: int
    skipped: bool = False
    optional: bool = False
    duration: float = 0.0
    notes: list[str] = field(default_factory=list)


def _parse_nonneg_int_attr(
    attrs: dict[str, str],
    key: str,
    *,
    required: bool = False,
) -> int:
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


def _read_junit_counts(xml_path: Path) -> tuple[int, int, int, int] | None:
    """Return ``(tests, failures, errors, skipped)`` via strict XXE-safe XML parsing.

    Rejects truncated or malformed XML, DTD/entity declarations (XXE / billion
    laughs), negative or non-integer attributes, inconsistent root/parent/child/testcase
    counts, empty ``<testsuites tests="N"/>`` without ``<testsuite>`` children,
    and non-JUnit root elements.
    """
    if not xml_path.is_file():
        return None
    try:
        content = xml_path.read_text(encoding="utf-8")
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
        raise ValueError("XML DTD and entity declarations are forbidden in JUnit reports")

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
            return 0, 0, 0, 0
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
    return total_tests, total_failures, total_errors, total_skipped


def _finalize_junit_stage(
    name: str,
    rc: int,
    junit_xml: Path,
    duration: float,
    notes: list[str] | None = None,
    *,
    label: str = "pytest",
) -> StageResult:
    """Validate JUnit outcomes so all-skipped or 0-test runs never report PASS."""
    base_notes = list(notes or [])
    if rc != 0:
        return StageResult(name, rc, duration=duration, notes=base_notes)
    counts = _read_junit_counts(junit_xml)
    if counts is None:
        return StageResult(
            name,
            1,
            duration=duration,
            notes=[*base_notes, f"{label} did not produce a valid JUnit report ({junit_xml.name})"],
        )
    tests, failures, errors, skipped = counts
    passed = tests - failures - errors - skipped
    if failures > 0 or errors > 0:
        return StageResult(
            name,
            1,
            duration=duration,
            notes=[
                *base_notes,
                f"{label} JUnit reported {failures} failure(s), {errors} error(s) despite exit code 0",
            ],
        )
    if tests <= 0:
        return StageResult(
            name,
            1,
            duration=duration,
            notes=[*base_notes, f"{label} collected 0 tests"],
        )
    if passed <= 0 and skipped > 0:
        return StageResult(
            name,
            0,
            skipped=True,
            optional=False,
            duration=duration,
            notes=[*base_notes, f"all {skipped} {label} test(s) were skipped (0 passed)"],
        )
    return StageResult(name, 0, duration=duration, notes=base_notes)


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------


def _stage_versions() -> StageResult:
    """Print tool versions for debugging."""
    _banner("STAGE 0  Tool versions")
    t0 = time.monotonic()
    _info(f"Python   : {sys.version}")
    _info(f"Platform : {platform.platform()}")
    _info(f"Docker   : {IS_DOCKER}  CI: {IS_CI}")
    npm = shutil.which("npm")
    node = shutil.which("node") or shutil.which("node.exe")
    if node:
        _run([node, "--version"], label="node --version")
    if npm:
        _run([npm, "--version"], label="npm --version")
    else:
        _warn("npm not found in PATH")
    return StageResult("versions", 0, duration=time.monotonic() - t0)


def _stage_npm_install(
    *,
    required: bool = False,
    required_packages: tuple[str, ...] = (),
    required_bins: tuple[str, ...] = (),
) -> StageResult:
    """Ensure node_modules are installed before any stage that depends on them."""
    t0 = time.monotonic()
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        _warn("npm not found")
        return StageResult(
            "npm-install",
            1 if required else 0,
            skipped=not required,
            duration=time.monotonic() - t0,
            notes=["npm not found"],
        )
    nm = ROOT / "node_modules"
    missing = _missing_node_requirements(packages=required_packages, bins=required_bins)
    if nm.exists() and any(nm.iterdir()) and not missing:
        return StageResult(
            "npm-install",
            0,
            skipped=True,
            optional=True,
            duration=time.monotonic() - t0,
            notes=["node_modules already present"],
        )
    reason = "node_modules missing or empty" if not nm.exists() or not any(nm.iterdir()) else "missing npm deps"
    _banner(f"STAGE 1c  npm install ({reason})")
    if missing:
        _info("Missing npm requirements: " + ", ".join(missing))
    rc = _run(_npm_install_args(npm), label="npm dependencies")
    if rc != 0:
        return StageResult("npm-install", rc, duration=time.monotonic() - t0, notes=["npm install failed"])
    missing = _missing_node_requirements(packages=required_packages, bins=required_bins)
    if missing:
        return StageResult(
            "npm-install",
            1,
            duration=time.monotonic() - t0,
            notes=["missing npm requirements after install: " + ", ".join(missing)],
        )
    return StageResult("npm-install", 0, duration=time.monotonic() - t0)


def _stage_pip_install(python: Path, *, required_modules: tuple[str, ...] = ()) -> StageResult:
    _banner("STAGE 1  Install / verify Python test dependencies")
    t0 = time.monotonic()
    if os.getenv("SKIP_VENV_INSTALL") == "1":
        _info("SKIP_VENV_INSTALL=1 — skipping pip install")
        _ensure_precommit_hooks()
        missing = _missing_py_modules(python, required_modules)
        if missing:
            return StageResult(
                "pip-install",
                1,
                duration=time.monotonic() - t0,
                notes=["missing Python requirements: " + ", ".join(missing)],
            )
        return StageResult("pip-install", 0, duration=time.monotonic() - t0, notes=["skipped via SKIP_VENV_INSTALL"])
    pip_env = os.environ.copy()
    if "PIP_CACHE_DIR" not in pip_env:
        _PIP_CACHE.mkdir(parents=True, exist_ok=True)
        pip_env["PIP_CACHE_DIR"] = str(_PIP_CACHE)
    # Keep bootstrap tooling current even when dependency files are unchanged.
    # pip-audit scans the active environment, so stale pip can fail a clean run.
    # Dependencies governed by uv.lock
    _run(
        [python, "-m", "pip", "install", "--quiet", "--upgrade", "pip"],
        label="pip self-upgrade (uv.lock governed)",
        env=pip_env,
    )
    hash_file = _VENV / ".req-hash"
    current_hash = _requirements_hash()
    if hash_file.exists() and hash_file.read_text().strip() == current_hash:
        missing = _missing_py_modules(python, required_modules)
        if not missing:
            _info("Requirements unchanged — skipping pip install")
            _ensure_precommit_hooks()
            return StageResult("pip-install", 0, duration=time.monotonic() - t0, notes=["requirements unchanged"])
        _info("Requirements hash unchanged but required modules are missing: " + ", ".join(missing))
    overall_rc = 0
    uv = ensure_uv(ROOT)
    req_file = _TMP_DIR / "locked-dev-requirements.txt"
    _TMP_DIR.mkdir(parents=True, exist_ok=True)
    export_rc = _run(
        [
            uv,
            "export",
            "--frozen",
            "--group",
            "dev",
            "--no-emit-project",
            "-o",
            str(req_file),
        ],
        label="uv export locked dev requirements",
        cwd=ROOT,
        env=pip_env,
    )
    if export_rc != 0:
        overall_rc = export_rc
    else:
        rc = _run(
            [
                uv,
                "pip",
                "install",
                # Governed by uv.lock
                "--python",
                str(python),
                "-r",
                str(req_file),
            ],
            label="uv pip install locked requirements from uv.lock",
            cwd=ROOT,
            env=pip_env,
        )
        if rc != 0:
            overall_rc = rc
    if overall_rc == 0:
        missing = _missing_py_modules(python, required_modules)
        if missing:
            overall_rc = 1
            _warn("Missing Python requirements after install: " + ", ".join(missing))
        else:
            hash_file.parent.mkdir(parents=True, exist_ok=True)
            hash_file.write_text(current_hash)
    _ensure_precommit_hooks()
    return StageResult("pip-install", overall_rc, duration=time.monotonic() - t0)


def _stage_python_lint(python: Path) -> StageResult:
    _banner("STAGE 1b  Python static analysis")
    t0 = time.monotonic()
    results_dir = _RESULTS_DIR
    overall_rc = 0
    notes: list[str] = []

    ruff = shutil.which("ruff") or shutil.which("ruff.exe")
    if ruff:
        results_dir.mkdir(parents=True, exist_ok=True)
        rc = _run(
            [
                ruff,
                "check",
                ".",
                "--output-format=json",
                "--output-file",
                str(results_dir / "ruff.json"),
                "--cache-dir",
                str(_TMP_DIR / "ruff-cache"),
            ],
            label="ruff check",
        )
        if rc not in (0, 1):  # 0 = clean, 1 = lint findings
            overall_rc = rc
            notes.append(f"ruff check failed (exit {rc})")
        rc_fmt = _run(
            [ruff, "format", "--check", ".", "--cache-dir", str(_TMP_DIR / "ruff-cache")], label="ruff format --check"
        )
        if rc_fmt != 0:
            overall_rc = rc_fmt
            notes.append(f"ruff format --check failed (exit {rc_fmt})")
    else:
        _skip("ruff not found — pip install ruff")
        notes.append("ruff not installed")

    if _py_module_available("mypy"):
        sources: list[str] = [str(p) for p in ROOT.glob("*.py")]
        sources.extend(str(ROOT / name) for name in ("scripts", "src/python", "tests") if (ROOT / name).exists())
        rc = _run(
            [
                python,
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
                r"(\.venv|node_modules|tmp|test-results|pytest-cache-files-.*|\.state)",
            ],
            label="mypy",
        )
        if rc != 0:
            overall_rc = rc
            notes.append(f"mypy failed (exit {rc})")
    else:
        _skip("mypy not installed — pip install mypy")
        notes.append("mypy not installed")

    if _py_module_available("bandit"):
        results_dir.mkdir(parents=True, exist_ok=True)
        rc = _run(
            [
                python,
                "-m",
                "bandit",
                "-r",
                ".",
                "-c",
                str(_BANDIT_CONFIG),
                "--severity-level",
                "medium",
                "-f",
                "json",
                "-o",
                str(results_dir / "bandit.json"),
            ],
            label="bandit",
        )
        if rc != 0:
            overall_rc = rc
            notes.append(f"bandit failed (exit {rc})")
    else:
        _skip("bandit not installed — pip install bandit")
        notes.append("bandit not installed")

    if _py_module_available("pip_audit"):
        results_dir.mkdir(parents=True, exist_ok=True)
        if not _is_https_reachable("pypi.org"):
            _skip("pip-audit skipped — network/TLS unavailable")
            notes.append("pip-audit skipped (network)")
        else:
            pip_audit_cache = _TMP_DIR / "pip-audit-cache"
            pip_audit_cache.mkdir(parents=True, exist_ok=True)
            pip_audit_env = os.environ.copy()
            pip_audit_env.update(
                {
                    # Keep cache local to project temp dir to avoid user-profile permission issues.
                    "PIP_AUDIT_CACHE_DIR": str(pip_audit_cache),
                    "PIP_CACHE_DIR": str(pip_audit_cache),
                }
            )
            pip_audit_report = results_dir / "pip-audit.json"
            rc = 1
            pip_audit_output = ""
            pip_audit_network_skipped = False
            for attempt in range(1, _PIP_AUDIT_MAX_ATTEMPTS + 1):
                with contextlib.suppress(OSError):
                    pip_audit_report.unlink(missing_ok=True)
                rc, pip_audit_output = _run_captured(
                    [
                        python,
                        "-m",
                        "pip_audit",
                        "--format",
                        "json",
                        "-o",
                        str(pip_audit_report),
                        "--progress-spinner",
                        "off",
                        "--timeout",
                        str(_PIP_AUDIT_HTTP_TIMEOUT_SECONDS),
                        "--cache-dir",
                        str(pip_audit_cache),
                    ],
                    label=f"pip-audit ({attempt}/{_PIP_AUDIT_MAX_ATTEMPTS})",
                    env=pip_audit_env,
                    timeout=_PIP_AUDIT_PROCESS_TIMEOUT_SECONDS,
                )
                if rc == 0 or pip_audit_report.exists():
                    break
                network_failure = rc == -1 or _looks_like_transient_network_failure(pip_audit_output)
                if network_failure and attempt < _PIP_AUDIT_MAX_ATTEMPTS:
                    _warn(f"pip-audit transient network/TLS failure on attempt {attempt}; retrying")
                    continue
                if network_failure:
                    pip_audit_network_skipped = True
                break

            if pip_audit_network_skipped:
                _skip("pip-audit skipped — network/TLS timeout")
                notes.append("pip-audit skipped (network timeout)")
            elif rc in (0, 1):
                # Parse the JSON report to split fixable CVEs (must-fix) from
                # advisory-only CVEs (no `fix_versions`). Policy matches
                # Console/Test Client `_step_pip_audit`: fixable CVEs fail the
                # suite, advisory-only CVEs pass with a note. Previous behavior
                # accepted rc=1 wholesale as "informational" which silently
                # masked fixable CVEs in transitive deps like urllib3.
                if not pip_audit_report.exists():
                    if rc != 0:
                        if _looks_like_transient_network_failure(pip_audit_output):
                            _skip("pip-audit skipped — network/TLS unavailable during scan")
                            notes.append("pip-audit skipped (network)")
                        else:
                            overall_rc = rc
                            notes.append("pip-audit: report missing after CVE exit")
                else:
                    try:
                        data = json.loads(pip_audit_report.read_text(encoding="utf-8"))
                        vulns = [v for dep in data.get("dependencies", []) for v in dep.get("vulns", [])]
                        fixable = [v for v in vulns if v.get("fix_versions")]
                        if fixable:
                            overall_rc = 1
                            notes.append(f"pip-audit: {len(fixable)} fixable CVE(s) — see test-results/pip-audit.json")
                        elif vulns:
                            notes.append(f"pip-audit: {len(vulns)} advisory CVE(s), none fixable")
                    except (OSError, ValueError) as exc:
                        # Could not parse the report. Fail closed only when
                        # pip-audit also returned a non-zero rc — otherwise the
                        # report is missing/empty for a benign reason (rc=0).
                        if rc != 0:
                            if _looks_like_transient_network_failure(pip_audit_output):
                                _skip("pip-audit skipped — network/TLS interrupted report generation")
                                notes.append("pip-audit skipped (network)")
                            else:
                                overall_rc = rc
                                notes.append(f"pip-audit: could not parse report ({exc})")
            elif rc not in (0, 1):
                # Tool error (not "vulns found"). Surface it so the runner
                # does not swallow real failures as advisory.
                if _looks_like_transient_network_failure(pip_audit_output):
                    _skip("pip-audit skipped — network/TLS unavailable during scan")
                    notes.append("pip-audit skipped (network)")
                else:
                    overall_rc = rc
                    notes.append(f"pip-audit: exit code {rc}")
    else:
        _skip("pip-audit not installed — pip install pip-audit")
        notes.append("pip-audit not installed")

    if _py_module_available("detect_secrets"):
        rc, output = _run_captured(
            [python, "-m", "detect_secrets", "scan"],
            label="detect-secrets scan",
            timeout=60,
        )
        if rc == 1:
            if "WinError 5" in output or "PermissionError" in output:
                _skip("detect-secrets skipped — Windows policy blocked multiprocessing")
                notes.append("detect-secrets skipped (Windows policy)")
                rc = 0
            else:
                # rc=1: secrets found OR tool error (e.g. git not in PATH on Windows).
                # Treat as advisory — detect-secrets is informational, not a hard gate.
                _warn("detect-secrets: advisory exit 1 (findings or environment issue)")
                notes.append("detect-secrets: advisory")
        elif rc == -1:
            _skip("detect-secrets skipped — timeout")
            notes.append("detect-secrets skipped (timeout)")
        elif rc not in (0, -1):
            # Keep detect-secrets advisory-only across all non-timeout exits.
            # Tool/environment errors can be transient in CI and should not
            # mask the deterministic lint/audit gates.
            _warn(f"detect-secrets: advisory exit {rc} (tool/environment)")
            notes.append(f"detect-secrets: advisory exit {rc}")
    else:
        _skip("detect-secrets not installed — pip install detect-secrets")
        notes.append("detect-secrets not installed")

    # Semgrep AI code review
    if _cmd_available("semgrep"):
        if not _is_https_reachable("semgrep.dev"):
            _warn("semgrep: network/TLS unavailable — rules not downloaded")
            notes.append("semgrep skipped (network)")
        else:
            results_dir.mkdir(parents=True, exist_ok=True)
            rc = _run(
                [
                    "semgrep",
                    "--config=p/default",
                    "--json",
                    "--output",
                    str(results_dir / "semgrep.json"),
                    "--exclude=.venv,.venv_test,.venv_ci",
                    "--exclude=test-results",
                    ".",
                ],
                label="semgrep",
                timeout=120,
            )
            if rc == -1:
                _skip("semgrep timed out (>120s) — skipped")
                notes.append("semgrep timed out")
            else:
                json_file = results_dir / "semgrep.json"
                if not json_file.exists():
                    _warn("semgrep: no output file (network/auth failure)")
                else:
                    try:
                        data = json.loads(json_file.read_text(encoding="utf-8"))
                        findings = data.get("results", [])
                        errors = [f for f in findings if f.get("extra", {}).get("severity") == "ERROR"]
                        warns = [f for f in findings if f.get("extra", {}).get("severity") == "WARNING"]
                        if errors:
                            _fail(f"semgrep: {len(errors)} error(s), {len(warns)} warning(s)")
                            overall_rc = 1
                        elif warns:
                            _warn(f"semgrep: 0 errors, {len(warns)} warning(s)")
                        else:
                            _ok(f"semgrep: {len(findings)} finding(s), none critical")
                    except Exception as exc:
                        _warn(f"semgrep: parse failed (rc={rc}): {exc}")
    else:
        _skip("semgrep not installed — pip install semgrep")
        notes.append("semgrep not installed")

    # pyright AI type inference — advisory only, never blocks the run
    if _cmd_available("pyright") or _py_module_available("pyright"):
        results_dir.mkdir(parents=True, exist_ok=True)
        cmd_py = (
            ["pyright", "--outputjson", "--pythonpath", sys.executable]
            if _cmd_available("pyright")
            else [sys.executable, "-m", "pyright", "--outputjson", "--pythonpath", sys.executable]
        )
        proc = subprocess.run(cmd_py, check=False, capture_output=True, text=True, cwd=str(ROOT))
        (results_dir / "pyright.json").write_text(proc.stdout or "{}", encoding="utf-8")
        try:
            data = json.loads(proc.stdout or "{}")
            summary = data.get("summary", {})
            py_errors = summary.get("errorCount", 0)
            py_warns = summary.get("warningCount", 0)
            if py_errors:
                _warn(f"pyright advisory only: {py_errors} type issue(s), {py_warns} warning(s)")
                notes.append(f"pyright advisory only: {py_errors} type issue(s)")
            elif py_warns:
                _warn(f"pyright advisory only: 0 type issues, {py_warns} warning(s)")
            else:
                _ok("pyright: 0 type issues, 0 warnings")
        except Exception:
            _warn("pyright: could not parse output")
    else:
        _skip("pyright not installed — pip install pyright")
        notes.append("pyright not installed")

    return StageResult("python-lint", overall_rc, duration=time.monotonic() - t0, notes=notes)


def _stage_python_unit(python: Path) -> StageResult:
    _banner("STAGE 2  Python unit tests (no server needed)")
    t0 = time.monotonic()
    results_dir = _RESULTS_DIR
    results_dir.mkdir(parents=True, exist_ok=True)
    junit_xml = results_dir / "pytest.xml"
    junit_xml.unlink(missing_ok=True)
    cmd: list = [
        python,
        "-m",
        "pytest",
        "tests/python/unit/",
        "-v",
        "--tb=short",
        "--no-header",
        f"--junitxml={junit_xml}",
    ]
    if _py_module_available("pytest_cov"):
        cmd += [
            "--cov=.",
            f"--cov-report=xml:{results_dir / 'coverage.xml'}",
            f"--cov-report=html:{results_dir / 'htmlcov-py'}",
            # fail_under threshold is in [tool.coverage.report] in pyproject.toml
        ]
    else:
        _skip("pytest-cov not installed — coverage skipped (pip install pytest-cov)")
    rc = _run(cmd, label="pytest unit")
    return _finalize_junit_stage("python-unit", rc, junit_xml, time.monotonic() - t0)


def _stage_js_lint() -> StageResult:
    _banner("STAGE 2b  JavaScript static analysis")
    t0 = time.monotonic()
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        _skip("npx not found — skipping JS lint")
        return StageResult("js-lint", 0, skipped=True)
    if not (ROOT / "node_modules").exists():
        _skip("node_modules not found — run npm install first")
        return StageResult("js-lint", 0, skipped=True, notes=["run npm install"])

    results_dir = _RESULTS_DIR
    overall_rc = 0
    notes: list[str] = []

    if (ROOT / "node_modules" / "eslint").exists():
        results_dir.mkdir(parents=True, exist_ok=True)
        rc = _run(
            [
                npx,
                "eslint",
                "src/",
                "--format",
                "json",
                "--output-file",
                str(results_dir / "eslint.json"),
                "--config",
                "eslint.config.mjs",
            ],
            label="eslint src/",
        )
        if rc not in (0, 1):  # 0 = clean, 1 = lint findings
            overall_rc = rc
    else:
        _skip(
            "eslint not installed in node_modules — run 'npm install' in IJT_Web_Client "
            "to enable JS lint (skipping is expected in production-image probes)"
        )
        notes.append("eslint not installed")

    if (ROOT / "node_modules" / "prettier").exists():
        rc = _run([npx, "prettier", "--check", "src/"], label="prettier --check src/")
        if rc != 0:
            overall_rc = rc
    else:
        _skip("prettier not in node_modules — npm install prettier")
        notes.append("prettier not installed")

    if npm:
        results_dir.mkdir(parents=True, exist_ok=True)
        rc, audit_output = _run_captured(
            [
                npm,
                "audit",
                "--omit=dev",
                "--package-lock-only",
                "--audit-level=high",
                "--json",
                "--fetch-timeout=10000",
                "--fetch-retries=1",
            ],
            label="npm audit",
            timeout=_NPM_AUDIT_TIMEOUT_SECONDS,
        )
        audit_report = results_dir / "npm-audit.json"
        audit_report.write_text(audit_output, encoding="utf-8")
        audit_rc, audit_note = _npm_audit_outcome(rc, audit_output)
        if audit_rc != 0:
            overall_rc = audit_rc
        if audit_note:
            if audit_rc == 0:
                _warn("npm audit registry unavailable; offline mode allows continuing")
            notes.append(audit_note)

    if (ROOT / "node_modules" / "depcheck").exists() or _cmd_available("depcheck"):
        results_dir.mkdir(parents=True, exist_ok=True)
        rc = _run_to_file(
            [npx, "depcheck", "--json"],
            results_dir / "depcheck.json",
            label="depcheck",
        )
        if rc not in (0, 1):  # 1 = unused deps found (informational)
            overall_rc = rc
    else:
        _skip("depcheck not installed — npm install -g depcheck")
        notes.append("depcheck not installed")

    if (ROOT / "node_modules" / "license-checker").exists() or _cmd_available("license-checker"):
        results_dir.mkdir(parents=True, exist_ok=True)
        rc = _run_to_file(
            [npx, "license-checker", "--json"],
            results_dir / "licenses.json",
            label="license-checker",
        )
        if rc != 0:
            overall_rc = rc
    else:
        _skip("license-checker not installed — npm install -g license-checker")
        notes.append("license-checker not installed")

    return StageResult("js-lint", overall_rc, duration=time.monotonic() - t0, notes=notes)


def _vitest_max_workers_cli_args() -> list[str]:
    """Pass ``--maxWorkers`` when ``IJT_VITEST_MAX_WORKERS`` is set (root Phase 1a)."""
    raw = os.getenv("IJT_VITEST_MAX_WORKERS")
    if raw is None or not raw.strip():
        return []
    try:
        workers = int(raw.strip())
    except ValueError:
        return []
    if workers < 1:
        return []
    return [f"--maxWorkers={workers}"]


def _stage_js_unit() -> StageResult:
    _banner("STAGE 3  JavaScript unit tests (vitest)")
    t0 = time.monotonic()
    notes: list[str] = []
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        _warn("npm not found — skipping JS unit tests")
        return StageResult("js-unit", 0, skipped=True)

    if not (ROOT / "node_modules").exists():
        _info("node_modules not found — running npm install")
        rc = _run(_npm_install_args(npm), label="npm dependencies")
        if rc != 0:
            return StageResult("js-unit", rc, duration=time.monotonic() - t0, notes=["npm install failed"])

    npx = shutil.which("npx") or shutil.which("npx.cmd")
    results_dir = _RESULTS_DIR
    has_coverage = (ROOT / "node_modules" / "@vitest" / "coverage-v8").exists() or (
        ROOT / "node_modules" / "@vitest" / "coverage-istanbul"
    ).exists()
    worker_args = _vitest_max_workers_cli_args()
    if worker_args:
        notes.append(worker_args[0])

    results_dir.mkdir(parents=True, exist_ok=True)
    vitest_xml_path = results_dir / "vitest.xml"
    vitest_xml_path.unlink(missing_ok=True)
    vitest_xml = str(vitest_xml_path).replace("\\", "/")

    if npx and has_coverage:
        rc = _run(
            [
                npm,
                "run",
                "test:unit:js:coverage",
                "--",
                "--reporter=default",
                "--reporter=junit",
                f"--outputFile.junit={vitest_xml}",
                "--coverage.reporter=lcov",
                "--coverage.reporter=json",
                "--coverage.reporter=cobertura",
                # "Lines : N%" — the gated metric; the root runner shows it in its summary
                "--coverage.reporter=text-summary",
                *worker_args,
            ],
            label="vitest --coverage",
        )
    else:
        if npx and not has_coverage:
            _skip("@vitest/coverage-v8 not installed — coverage skipped (npm install --save-dev @vitest/coverage-v8)")
        cmd = [
            npm,
            "run",
            "test:unit:js",
            "--",
            "--reporter=default",
            "--reporter=junit",
            f"--outputFile.junit={vitest_xml}",
            *worker_args,
        ]
        rc = _run(cmd, label="vitest")
    return _finalize_junit_stage("js-unit", rc, vitest_xml_path, time.monotonic() - t0, notes=notes, label="vitest")


def _stage_js_performance(private_modules: str = "auto", *, required: bool = False) -> StageResult:
    """Run timing-sensitive Envelope budgets without concurrent test workloads."""
    _banner("STAGE 3b  Private Envelope performance budgets (isolated)")
    t0 = time.monotonic()
    normalized_private_mode = private_modules.strip().lower()
    if normalized_private_mode == "skip":
        note = "optional private Envelope performance tests disabled via --private-modules=skip"
        _skip(note)
        return StageResult(
            "private-envelope-performance",
            0,
            skipped=True,
            optional=not required,
            duration=time.monotonic() - t0,
            notes=[note],
        )
    if not (
        _OPTIONAL_PRIVATE_ENVELOPE_PERFORMANCE_TEST.is_file() and _OPTIONAL_PRIVATE_ENVELOPE_PERFORMANCE_DATA.is_file()
    ):
        note = "optional private Envelope performance fixtures not available"
        _skip(note)
        return StageResult(
            "private-envelope-performance",
            0,
            skipped=True,
            optional=not required,
            duration=time.monotonic() - t0,
            notes=[note],
        )

    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        return StageResult(
            "private-envelope-performance",
            1,
            duration=time.monotonic() - t0,
            notes=["npm not found"],
        )
    results_dir = _RESULTS_DIR
    results_dir.mkdir(parents=True, exist_ok=True)
    perf_xml_path = results_dir / "vitest-performance.xml"
    perf_xml_path.unlink(missing_ok=True)
    perf_xml = str(perf_xml_path).replace("\\", "/")
    rc = _run(
        [
            npm,
            "run",
            "test:unit:js:performance",
            "--",
            "--reporter=default",
            "--reporter=junit",
            f"--outputFile.junit={perf_xml}",
        ],
        label="vitest performance budgets",
    )
    return _finalize_junit_stage(
        "private-envelope-performance",
        rc,
        perf_xml_path,
        time.monotonic() - t0,
        label="vitest performance",
    )


def _optional_private_envelope_missing_reason() -> str | None:
    if not _OPTIONAL_PRIVATE_ENVELOPE_DIR.exists():
        return "optional private Envelope module not checked out"
    if not (_OPTIONAL_PRIVATE_ENVELOPE_DIR / "package.json").is_file():
        return "optional private Envelope module is missing package.json"
    if not _OPTIONAL_PRIVATE_ENVELOPE_ENTRYPOINT.is_file():
        return "optional private Envelope module entry point is missing"
    return None


def _stage_optional_private_module_static(mode: str, python: Path) -> StageResult:
    _banner("STAGE 3b  Optional private Envelope static checks")
    t0 = time.monotonic()
    normalized_mode = mode.strip().lower()
    if normalized_mode == "skip":
        _skip("optional private Envelope checks disabled (--private-modules=skip)")
        return StageResult(
            "private-module-static",
            0,
            skipped=True,
            optional=True,
            duration=time.monotonic() - t0,
            notes=["disabled via --private-modules=skip"],
        )

    missing_reason = _optional_private_envelope_missing_reason()
    if missing_reason:
        if normalized_mode == "require":
            _fail(missing_reason)
            return StageResult(
                "private-module-static",
                1,
                duration=time.monotonic() - t0,
                notes=[missing_reason],
            )
        _skip(f"{missing_reason} — skipping optional private checks")
        return StageResult(
            "private-module-static",
            0,
            skipped=True,
            optional=True,
            duration=time.monotonic() - t0,
            notes=[missing_reason],
        )

    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        _warn("npm not found — cannot validate optional private Envelope module")
        return StageResult(
            "private-module-static",
            1,
            duration=time.monotonic() - t0,
            notes=["npm not found"],
        )

    missing_requirements = _missing_node_requirements(
        packages=_OPTIONAL_PRIVATE_ENVELOPE_REQUIRED_PACKAGES,
        bins=_OPTIONAL_PRIVATE_ENVELOPE_REQUIRED_BINS,
        project_root=_OPTIONAL_PRIVATE_ENVELOPE_DIR,
    )
    envelope_node_modules = _OPTIONAL_PRIVATE_ENVELOPE_DIR / "node_modules"
    if not envelope_node_modules.exists() or missing_requirements:
        if missing_requirements:
            _info("Optional Envelope npm requirements missing: " + ", ".join(missing_requirements))
        rc = _run(
            _npm_install_args(npm, project_root=_OPTIONAL_PRIVATE_ENVELOPE_DIR),
            cwd=_OPTIONAL_PRIVATE_ENVELOPE_DIR,
            label="Envelope npm dependencies",
        )
        if rc != 0:
            return StageResult(
                "private-module-static",
                rc,
                duration=time.monotonic() - t0,
                notes=["Envelope npm install failed"],
            )
        missing_requirements = _missing_node_requirements(
            packages=_OPTIONAL_PRIVATE_ENVELOPE_REQUIRED_PACKAGES,
            bins=_OPTIONAL_PRIVATE_ENVELOPE_REQUIRED_BINS,
            project_root=_OPTIONAL_PRIVATE_ENVELOPE_DIR,
        )
        if missing_requirements:
            return StageResult(
                "private-module-static",
                1,
                duration=time.monotonic() - t0,
                notes=["missing Envelope npm requirements after install: " + ", ".join(missing_requirements)],
            )

    lint_rc = _run([npm, "run", "lint:all"], cwd=_OPTIONAL_PRIVATE_ENVELOPE_DIR, label="Envelope lint")
    test_rc = _run([npm, "run", "test"], cwd=_OPTIONAL_PRIVATE_ENVELOPE_DIR, label="Envelope tests")
    # Run the Envelope module's own Python unit suite (mirrors the JS `npm test`
    # lane). It lives outside IJT's `testpaths=["tests"]`, so pass the directory
    # explicitly; its conftest wires the tool dir onto sys.path.
    py_test_rc = 0
    envelope_py_tests = _OPTIONAL_PRIVATE_ENVELOPE_DIR / "python" / "tests"
    if envelope_py_tests.is_dir():
        py_test_rc = _run(
            [
                str(python),
                "-m",
                "pytest",
                "-o",
                "asyncio_default_fixture_loop_scope=function",
                "-p",
                "no:cacheprovider",
                str(envelope_py_tests),
            ],
            cwd=ROOT,
            label="Envelope Python tests",
        )
    overall_rc = lint_rc or test_rc or py_test_rc
    notes: list[str] = []
    if lint_rc != 0:
        notes.append("Envelope lint failed")
    if test_rc != 0:
        notes.append("Envelope tests failed")
    if py_test_rc != 0:
        notes.append("Envelope Python tests failed")
    return StageResult(
        "private-module-static",
        overall_rc,
        duration=time.monotonic() - t0,
        notes=notes,
    )


def _run_phase1_lane(stages: list[Callable[[], StageResult]]) -> list[StageResult]:
    """Run one language lane sequentially while the other lane runs in parallel."""
    return [stage() for stage in stages]


def _run_combined_phase1(
    python: Path,
    private_modules: str,
    *,
    include_performance: bool = True,
) -> list[StageResult]:
    """Run independent Python and JavaScript Phase 1 lanes concurrently.

    GitHub Actions already executes these lanes as separate parallel jobs. The
    combined local runner uses the same boundary so its elapsed time is the
    slower lane rather than the sum of both lanes.
    """
    python_stages: list[Callable[[], StageResult]] = [
        lambda: _stage_python_lint(python),
        lambda: _stage_python_unit(python),
        _stage_infra_lint,
    ]
    js_stages: list[Callable[[], StageResult]] = [
        _stage_js_lint,
        _stage_js_unit,
        lambda: _stage_optional_private_module_static(private_modules, python),
    ]
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="phase1") as executor:
        python_future = executor.submit(_run_phase1_lane, python_stages)
        js_future = executor.submit(_run_phase1_lane, js_stages)
        lane_results = [*python_future.result(), *js_future.result()]
    if include_performance:
        lane_results.append(_stage_js_performance(private_modules))
    return lane_results


def _stage_python_live(python: Path) -> StageResult:
    _banner("STAGE 4  Python live tests (OPC UA + WebSocket backend)")
    t0 = time.monotonic()
    results_dir = _RESULTS_DIR
    results_dir.mkdir(parents=True, exist_ok=True)
    junit_xml = results_dir / "pytest-live.xml"
    junit_xml.unlink(missing_ok=True)
    rc = _run(
        [
            python,
            "-m",
            "pytest",
            "tests/python/live/",
            "-v",
            "--tb=short",
            "--no-header",
            "--timeout=120",
            f"--junitxml={junit_xml}",
        ],
        label="pytest live",
    )
    return _finalize_junit_stage("python-live", rc, junit_xml, time.monotonic() - t0)


def _stage_pytest_group(
    python: Path,
    *,
    name: str,
    title: str,
    targets: list[str],
    timeout: int = 300,
) -> StageResult:
    _banner(title)
    t0 = time.monotonic()
    results_dir = _RESULTS_DIR
    results_dir.mkdir(parents=True, exist_ok=True)
    junit_xml = results_dir / f"{name}.xml"
    junit_xml.unlink(missing_ok=True)
    rc = _run(
        [
            python,
            "-m",
            "pytest",
            *targets,
            "-v",
            "--tb=short",
            "--no-header",
            "--timeout=120",
            f"--junitxml={junit_xml}",
        ],
        label=f"pytest {name}",
        timeout=timeout,
    )
    return _finalize_junit_stage(name, rc, junit_xml, time.monotonic() - t0)


def _stage_python_opcua(python: Path) -> StageResult:
    return _stage_pytest_group(
        python,
        name="python-opcua",
        title="STAGE 4a  Python OPC UA live tests",
        targets=[
            "tests/python/live/test_opcua_live.py::TestOpcuaDirectConnection",
            "tests/python/live/test_opcua_live.py::TestOpcuaSubscription",
            "tests/python/live/test_opcua_methods.py",
        ],
        timeout=420,
    )


def _stage_python_backend(python: Path) -> StageResult:
    return _stage_pytest_group(
        python,
        name="python-backend",
        title="STAGE 4b  Python WebSocket backend contract tests",
        targets=[
            "tests/python/live/test_opcua_live.py::TestBackendWebSocket",
            "tests/python/live/test_opcua_live.py::TestResponseTimeSLA",
            "tests/python/integration/",
        ],
        timeout=360,
    )


def _stage_python_lifecycle(python: Path) -> StageResult:
    return _stage_pytest_group(
        python,
        name="python-lifecycle",
        title="STAGE 4c  Python WebSocket lifecycle tests",
        targets=[
            "tests/python/live/test_opcua_live.py::TestWebSocketLifecycle",
        ],
        timeout=240,
    )


def _stage_playwright_install() -> StageResult:
    _banner("STAGE 5  Install Playwright browsers")
    t0 = time.monotonic()
    playwright = _node_bin_path("playwright")
    if playwright is None:
        _warn("local Playwright CLI not found - run npm install first")
        return StageResult(
            "playwright-install",
            1,
            duration=time.monotonic() - t0,
            notes=["local Playwright CLI not found"],
        )

    if _playwright_chromium_available():
        return StageResult(
            "playwright-install",
            0,
            duration=time.monotonic() - t0,
            notes=["chromium browser already installed"],
        )

    tls_note = _node_tls_download_preflight(_node_executable_path())
    tls_bypass = False
    if tls_note:
        _warn(tls_note)
        _info("Retrying playwright install with TLS verification disabled (install subprocess only)")
        tls_bypass = True

    env = os.environ.copy()
    if tls_bypass:
        env["NODE_TLS_REJECT_UNAUTHORIZED"] = "0"

    if IS_WINDOWS:
        rc = _run(
            [playwright, "install", "chromium"],
            label="playwright install chromium",
            env=env,
        )
    else:
        rc = _run(
            [playwright, "install", "chromium", "--with-deps"],
            label="playwright install chromium --with-deps",
            env=env,
        )
        # In GitHub Integration, ``live-webclient-browser`` runs inside the
        # owned browser CI image. Chromium and its Linux libraries are baked
        # into that image, so this stage should normally short-circuit before
        # reaching the install command. If a CI-shaped run ever reaches this
        # fallback path, ``--with-deps`` is still required: falling back to a
        # bare ``playwright install chromium`` after ``--with-deps`` fails
        # would let the install stage report success while the browser would
        # crash at first launch because libnss3/libatk/etc. are missing.
        # In CI we therefore fail fast on ``--with-deps`` failure so the job
        # surfaces the real cause instead of a later opaque browser-launch
        # error in the Playwright suite.
        #
        # On a local developer Linux machine the system libraries are
        # almost always already installed by the distro, so the bare
        # fallback is still useful when ``--with-deps`` only fails
        # because ``sudo`` is unavailable or the package manager is
        # locked. The fallback is therefore gated to non-CI Linux.
        if rc != 0 and not IS_CI:
            _warn("--with-deps failed, retrying without it (local Linux only)")
            rc = _run(
                [playwright, "install", "chromium"],
                label="playwright install chromium",
                env=env,
            )
    if rc != 0:
        _warn("Playwright browser install failed")
        return StageResult(
            "playwright-install",
            rc if rc > 0 else 1,
            duration=time.monotonic() - t0,
            notes=[
                "Browser download failed - configure proxy/CA certs and run 'npm install' then 'npm run test:e2e:smoke'"
            ],
        )
    notes = ["installed with TLS bypass for CDN download"] if tls_bypass else []
    return StageResult("playwright-install", rc, duration=time.monotonic() - t0, notes=notes)


def _stage_playwright_ffmpeg_install() -> StageResult:
    _banner("STAGE Compatibility Smoke Setup  Install Playwright ffmpeg")
    t0 = time.monotonic()
    playwright = _node_bin_path("playwright")
    if playwright is None:
        _warn("local Playwright CLI not found - run npm install first")
        return StageResult(
            "playwright-ffmpeg-install",
            1,
            duration=time.monotonic() - t0,
            notes=["local Playwright CLI not found"],
        )

    rc = _run(
        [playwright, "install", "ffmpeg"],
        label="playwright install ffmpeg",
        env=os.environ.copy(),
        timeout=180,
    )
    if rc != 0:
        _warn("Playwright ffmpeg install failed")
        return StageResult(
            "playwright-ffmpeg-install",
            rc if rc > 0 else 1,
            duration=time.monotonic() - t0,
            notes=["ffmpeg download failed"],
        )
    return StageResult("playwright-ffmpeg-install", rc, duration=time.monotonic() - t0)


def _playwright_chromium_available() -> bool:
    node = shutil.which("node") or shutil.which("node.exe")
    if not node:
        return False
    script = (
        "const { chromium } = require('playwright');"
        "const fs = require('fs');"
        "process.exit(fs.existsSync(chromium.executablePath()) ? 0 : 1);"
    )
    rc, _output = _run_captured(
        [node, "-e", script],
        label="playwright chromium availability",
        timeout=15,
    )
    return rc == 0


def _stage_playwright_smoke() -> StageResult:
    _banner("STAGE 6  Playwright smoke tests (static HTML, no server needed)")
    t0 = time.monotonic()
    playwright = _node_bin_path("playwright")
    if playwright is None:
        return StageResult("playwright-smoke", 1, notes=["local Playwright CLI not found"])
    results_dir = _RESULTS_DIR
    results_dir.mkdir(parents=True, exist_ok=True)
    junit_xml = results_dir / "playwright-smoke.xml"
    junit_xml.unlink(missing_ok=True)
    run_env = {**os.environ, "PLAYWRIGHT_JUNIT_OUTPUT_FILE": str(junit_xml)}
    rc = _run(
        [playwright, "test", "--project=smoke", "--reporter=line,junit"],
        env=run_env,
        label="playwright smoke",
    )
    return _finalize_junit_stage(
        "playwright-smoke",
        rc,
        junit_xml,
        time.monotonic() - t0,
        label="playwright smoke",
    )


def _stage_playwright_project(
    *,
    project: str,
    name: str,
    title: str,
    ws_url: str,
    ui_url: str,
    timeout: int = 600,
    workers: int | None = None,
    extra_env: dict[str, str] | None = None,
    config: str | None = None,
) -> StageResult:
    _banner(title)
    t0 = time.monotonic()
    playwright = _node_bin_path("playwright")
    if playwright is None:
        return StageResult(name, 1, notes=["local Playwright CLI not found"])

    results_dir = _RESULTS_DIR
    results_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["WS_TEST_URL"] = ws_url
    env["PLAYWRIGHT_TEST_BASE_URL"] = ui_url
    env["UI_TEST_BASE_URL"] = ui_url
    env.setdefault("UI_TEST_PORT", str(_parse_http_port(ui_url)))
    if workers is not None:
        env["IJT_PLAYWRIGHT_WORKERS"] = str(workers)
    if extra_env:
        env.update(extra_env)

    try:
        shard_arg, shard_label = _parse_playwright_shard(env.get("IJT_PLAYWRIGHT_SHARD"))
    except ValueError as exc:
        return StageResult(name, 1, notes=[str(exc)])
    junit_name = f"{name}{shard_label}.xml" if shard_label else f"{name}.xml"

    junit_xml = results_dir / junit_name
    junit_xml.unlink(missing_ok=True)
    run_env = {**env, "PLAYWRIGHT_JUNIT_OUTPUT_FILE": str(junit_xml)}
    cmd = [playwright, "test", f"--project={project}", "--reporter=line,junit"]
    if config is not None:
        cmd.append(f"--config={config}")
    if workers is not None:
        cmd.append(f"--workers={workers}")
    if shard_arg:
        cmd.append(shard_arg)
    rc = _run(
        cmd,
        env=run_env,
        label=f"playwright {project}{shard_label}",
        timeout=timeout,
    )
    return _finalize_junit_stage(
        name,
        rc,
        junit_xml,
        time.monotonic() - t0,
        label=f"playwright {project}",
    )


def _stage_playwright_e2e(ws_url: str, ui_url: str) -> StageResult:
    _banner("STAGE 7  Playwright E2E — features + regression")
    t0 = time.monotonic()
    features = _stage_playwright_project(
        project="features",
        name="playwright-features",
        title="STAGE 7a  Playwright E2E — features",
        ws_url=ws_url,
        ui_url=ui_url,
        timeout=480,
    )
    regression = _stage_playwright_project(
        project="regression",
        name="playwright-regression",
        title="STAGE 7b  Playwright E2E — regression",
        ws_url=ws_url,
        ui_url=ui_url,
        timeout=360,
    )
    notes = [*features.notes, *regression.notes]
    if features.rc != 0 or regression.rc != 0:
        rc = features.rc if features.rc != 0 else regression.rc
        return StageResult("playwright-e2e", rc, duration=time.monotonic() - t0, notes=notes)
    if features.skipped and regression.skipped:
        return StageResult("playwright-e2e", 0, skipped=True, duration=time.monotonic() - t0, notes=notes)
    if features.skipped or regression.skipped:
        return StageResult(
            "playwright-e2e",
            1,
            duration=time.monotonic() - t0,
            notes=["partial playwright-e2e skip", *notes],
        )
    return StageResult("playwright-e2e", 0, duration=time.monotonic() - t0, notes=notes)


def _stage_playwright_features(
    ws_url: str,
    ui_url: str,
    *,
    workers: int | None = None,
    extra_env: dict[str, str] | None = None,
) -> StageResult:
    feature_env = dict(extra_env or {})
    if workers:
        feature_env.setdefault("IJT_E2E_BACKEND_WORKERS", str(workers))
    return _stage_playwright_project(
        project="features",
        name="playwright-features",
        title="STAGE 7a  Playwright E2E — features",
        ws_url=ws_url,
        ui_url=ui_url,
        timeout=_PLAYWRIGHT_FEATURE_TIMEOUT,
        workers=workers,
        extra_env=feature_env,
    )


def _stage_playwright_regression(ws_url: str, ui_url: str) -> StageResult:
    return _stage_playwright_project(
        project="regression",
        name="playwright-regression",
        title="STAGE 7b  Playwright E2E — regression",
        ws_url=ws_url,
        ui_url=ui_url,
        timeout=360,
    )


def _stage_playwright_compatibility_smoke(ws_url: str, ui_url: str) -> StageResult:
    return _stage_playwright_project(
        project="compatibility-smoke",
        name="playwright-compatibility-smoke",
        title="STAGE Compatibility Smoke  Web Client browser file handling",
        ws_url=ws_url,
        ui_url=ui_url,
        timeout=360,
        workers=1,
        config="playwright.compatibility-smoke.config.mjs",
    )


def _stage_infra_lint() -> StageResult:
    _banner("STAGE Infra  Dockerfile / YAML / Compose linting")
    t0 = time.monotonic()
    results_dir = _RESULTS_DIR
    overall_rc = 0
    notes: list[str] = []
    # Hosted CI (phase1-python) must never soft-skip a missing linter/config/Dockerfile.
    # Inside the Web image (ijt_tests / IS_DOCKER) those host tools are not shipped —
    # Dockerfile packaging is gated by docker-smoke's in-image contracts + pre-commit.
    strict = IS_GITHUB_ACTIONS and not running_in_docker()

    def _unavailable(message: str) -> None:
        nonlocal overall_rc
        if strict:
            _fail(f"{message} (required in CI)")
            overall_rc = overall_rc or 1
            notes.append(message)
        else:
            _skip(message)

    # hadolint: pinned, SHA-256-verified binary (scripts/ensure_hadolint.py) with the
    # shared repo-root .hadolint.yaml policy (same as pre-commit and the Server runner).
    dockerfile = ROOT / "Dockerfile"
    hadolint_config = _REPO_ROOT / ".hadolint.yaml"
    if not dockerfile.is_file():
        _unavailable("Dockerfile not found — cannot run hadolint")
    elif not hadolint_config.is_file():
        _unavailable(f"shared hadolint config not found: {hadolint_config}")
    else:
        hadolint: str | None = None
        try:
            from ensure_hadolint import ensure_hadolint  # noqa: PLC0415 — scripts/ not shipped in the image

            hadolint = str(ensure_hadolint(_REPO_ROOT))
        except (ImportError, RuntimeError) as exc:
            _unavailable(f"hadolint unavailable: {exc}")
        if hadolint:
            results_dir.mkdir(parents=True, exist_ok=True)
            rc = _run_to_file(
                [hadolint, "--config", str(hadolint_config), "Dockerfile", "--format", "json"],
                results_dir / "hadolint.json",
                label="hadolint Dockerfile",
            )
            if rc != 0:
                overall_rc = rc
                notes.append("hadolint reported Dockerfile issues")

    # yamllint: same pinned package + explicit -c as the pre-commit hook.
    yamllint_config = ROOT / ".yamllint.yml"
    compose_files = [
        ROOT / "docker-compose.yml",
        ROOT / "docker-compose.smoke.yml",
    ]
    if importlib.util.find_spec("yamllint") is not None:
        yamllint_cmd: list[str] | None = [sys.executable, "-m", "yamllint"]
    else:
        yamllint_exe = shutil.which("yamllint") or shutil.which("yamllint.exe")
        yamllint_cmd = [yamllint_exe] if yamllint_exe else None
    if yamllint_cmd is None:
        _unavailable("yamllint not found — uv sync (dev group pins yamllint)")
    elif not yamllint_config.is_file():
        _unavailable(f"yamllint config not found: {yamllint_config}")
    else:
        for compose_yml in compose_files:
            if not compose_yml.is_file():
                continue
            rc = _run(
                [*yamllint_cmd, "-c", str(yamllint_config), "-f", "parsable", compose_yml.name],
                label=f"yamllint {compose_yml.name}",
            )
            if rc != 0:
                overall_rc = rc
                notes.append(f"yamllint failed for {compose_yml.name}")

    docker = shutil.which("docker") or shutil.which("docker.exe")
    compose_yml = ROOT / "docker-compose.yml"
    if docker and compose_yml.exists():
        rc = _run([docker, "compose", "config", "--quiet"], label="docker compose config --quiet")
        if rc != 0:
            overall_rc = rc
            notes.append("docker compose config failed")
        smoke_compose = ROOT / "docker-compose.smoke.yml"
        if smoke_compose.is_file():
            rc = _run(
                [docker, "compose", "-f", str(smoke_compose), "config", "--quiet"],
                label="docker compose -f docker-compose.smoke.yml config --quiet",
            )
            if rc != 0:
                overall_rc = rc
                notes.append("docker compose smoke config failed")
    elif not docker:
        _skip("docker not found — skipping compose config validation")

    return StageResult("infra-lint", overall_rc, duration=time.monotonic() - t0, notes=notes)


# ---------------------------------------------------------------------------
# Phase 2 — OPC UA server auto-launch helpers
# ---------------------------------------------------------------------------
_SERVER_COMPOSE_DIR = ROOT.parent.parent.parent / "OPC_UA_Servers" / "Release2"


def _capture_compose_failure_logs(
    compose_dir: Path,
    *,
    service: str,
    docker: str,
    label: str,
    project: str | None = None,
) -> None:
    """Best-effort capture of compose logs into ``test-results/readiness/``.

    Delegates to :func:`ijt_live_readiness.capture_compose_logs_on_failure`
    so every IJT compose-up callsite captures failure logs identically. The
    diagnostics file lands under the Web Client's ``test-results/`` tree,
    which is already covered by the integration workflow upload step.
    """
    try:
        # The shared readiness module is stdlib-only at module scope, but
        # importing it here defers any sys.path manipulation until we
        # actually need the helper.
        scripts_dir = _REPO_ROOT / "scripts"
        if scripts_dir.is_dir() and str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        from ijt_live_readiness import (  # noqa: PLC0415 — deferred import
            capture_compose_logs_on_failure,
        )
    except ImportError:  # pragma: no cover — defensive only
        return
    diag_dir = _RESULTS_DIR / "readiness"
    capture_compose_logs_on_failure(
        diag_dir,
        compose_dir,
        f"{service}-{label}",
        project=project,
        docker_executable=docker,
    )


_WINDOWS_SIMULATOR_EXE = _SERVER_COMPOSE_DIR / "OPC_UA_IJT_Server_Simulator" / "opcua_ijt_demo_application.exe"
_LINUX_SIMULATOR_EXE = _SERVER_COMPOSE_DIR / "OPC_UA_IJT_Server_Simulator_Linux" / "opcua_ijt_demo_application"
_WELL_KNOWN_SIMULATOR_PATHS: list[Path] = (
    [_WINDOWS_SIMULATOR_EXE, _LINUX_SIMULATOR_EXE] if IS_WINDOWS else [_LINUX_SIMULATOR_EXE, _WINDOWS_SIMULATOR_EXE]
)
# The OPC UA server port this client connects to.  Defined once here so every
# reference below derives from it — change the port in one place only.
_OPCUA_SERVER_PORT = 40463
_COMPATIBILITY_SMOKE_OPCUA_SERVER_PORT = 40468
_COMPATIBILITY_SMOKE_WS_URL = "ws://localhost:8004"
_COMPATIBILITY_SMOKE_UI_URL = "http://127.0.0.1:3007"
_MAX_SIMULATOR_INSTANCE_PATH = 100
_SIMULATOR_INSTANCE_ROOT_ENV = "IJT_SIMULATOR_INSTANCE_ROOT"
_server_tmp_dir: Path | None = None  # set by _launch_simulator_on_port; cleared in _stop_opcua_server


def _parse_int_env(name: str, default: int) -> int:
    """Parse an integer environment variable, falling back to *default* on bad input.

    Warns on stderr when the value is not a valid integer.  The warning is
    suppressed on venv-relaunched invocations (``_IJT_RELAUNCHED=1``) to avoid
    printing the same message twice when the outer bootstrap process re-execs
    this script under the isolated venv.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        # Suppress the duplicate warning in the inner (venv-relaunched) process.
        if not os.environ.get("_IJT_RELAUNCHED"):
            import warnings

            warnings.warn(
                f"IJT: {name}={raw!r} is not a valid integer — using default {default}",
                stacklevel=2,
            )
        return default


# Configurable Docker readiness timeout (seconds).  90 s is ample for most
# environments; override with IJT_DOCKER_TIMEOUT=<seconds> for slow CI runners.
_DOCKER_TIMEOUT = _parse_int_env("IJT_DOCKER_TIMEOUT", 90)
_DOCKER_BUILD_TIMEOUT = _parse_int_env("IJT_DOCKER_BUILD_TIMEOUT", 1200)
_DOCKER_HTTP_PORT = _parse_int_env("WEB_CLIENT_HTTP_PORT", 3000)
_DOCKER_WS_PORT = _parse_int_env("WEB_CLIENT_WS_PORT", 8001)
_PLAYWRIGHT_FEATURE_WORKERS = _parse_int_env("IJT_PLAYWRIGHT_FEATURE_WORKERS", 1 if IS_CI else 4)
_PLAYWRIGHT_FEATURE_TIMEOUT = _parse_int_env("IJT_PLAYWRIGHT_FEATURE_TIMEOUT", 600)


def _parse_playwright_shard(raw: str | None) -> tuple[str | None, str]:
    """Parse ``IJT_PLAYWRIGHT_SHARD`` (``"N/M"``) into a Playwright CLI flag.

    Returns ``(shard_arg, shard_label)`` where ``shard_arg`` is either
    ``"--shard=N/M"`` or ``None`` when unset, and ``shard_label`` is
    ``"-shard-NofM"`` (suitable for filenames) or ``""`` when no shard is
    requested.

    Empty/whitespace input is treated as unset. Non-empty invalid input fails
    closed so a misconfigured CI shard cannot silently run the full suite and
    distort coverage or timing data.
    """
    if raw is None or not raw.strip():
        return (None, "")
    text = raw.strip()
    parts = text.split("/")
    if len(parts) == 2:
        try:
            shard = int(parts[0])
            total = int(parts[1])
        except ValueError:
            shard = total = 0
        if shard >= 1 and total >= 1 and shard <= total:
            return (f"--shard={shard}/{total}", f"-shard-{shard}of{total}")
    raise ValueError(f"IJT_PLAYWRIGHT_SHARD must be 'N/M' with integers satisfying 1 <= N <= M; got {raw!r}")


def _apply_compatibility_smoke_defaults(args: argparse.Namespace) -> None:
    """Give Web Client Compatibility Smoke its own local service ports by default."""
    if (
        not os.getenv("OPCUA_SERVER_PORT")
        and not os.getenv("OPCUA_TEST_ENDPOINT")
        and not os.getenv("OPCUA_SERVER_URL")
    ):
        os.environ["OPCUA_SERVER_PORT"] = str(_COMPATIBILITY_SMOKE_OPCUA_SERVER_PORT)
        args.opcua_endpoint = f"opc.tcp://localhost:{_COMPATIBILITY_SMOKE_OPCUA_SERVER_PORT}"
    if not os.getenv("WS_TEST_URL") and args.ws_url == "ws://localhost:8001":
        args.ws_url = _COMPATIBILITY_SMOKE_WS_URL
    if not os.getenv("UI_TEST_BASE_URL") and args.ui_url == "http://127.0.0.1:3000":
        args.ui_url = _COMPATIBILITY_SMOKE_UI_URL


@dataclass
class _OpcuaServerInstance:
    port: int
    proc: subprocess.Popen | None
    tmp_dir: Path | None


def _opcua_server_port() -> int:
    return int(os.getenv("OPCUA_SERVER_PORT", str(_OPCUA_SERVER_PORT)))


def _set_opcua_test_endpoint(port: int) -> None:
    os.environ["OPCUA_TEST_ENDPOINT"] = f"opc.tcp://localhost:{port}"


def _set_opcua_prestarted_port(port: int) -> None:
    os.environ[_OPCUA_PRESTARTED_PORT_ENV] = str(port)


def _clear_opcua_runner_env() -> None:
    os.environ.pop("OPCUA_TEST_ENDPOINT", None)
    os.environ.pop(_OPCUA_PRESTARTED_PORT_ENV, None)


def _opcua_server_log_paths(port: int, *, log_suffix: str | None = None) -> tuple[Path, Path]:
    suffix = log_suffix or ""
    return (
        _RESULTS_DIR / f"opcua-server-{port}{suffix}.out.log",
        _RESULTS_DIR / f"opcua-server-{port}{suffix}.err.log",
    )


def _opcua_server_log_hint(port: int, *, log_suffix: str | None = None) -> str:
    out_log, err_log = _opcua_server_log_paths(port, log_suffix=log_suffix)
    return f"see {out_log} and {err_log}"


def _opcua_err_log_tail(port: int, *, log_suffix: str | None = None, max_lines: int = 40, max_bytes: int = 8192) -> str:
    _, err_log = _opcua_server_log_paths(port, log_suffix=log_suffix)
    try:
        raw = err_log.read_bytes()
    except OSError:
        return ""
    text = raw[-max_bytes:].decode("utf-8", errors="replace")
    return "\n".join(text.splitlines()[-max_lines:])


def _simulator_failure_details(port: int, *, log_suffix: str | None = None) -> tuple[list[str], str]:
    _, err_log = _opcua_server_log_paths(port, log_suffix=log_suffix)
    return extract_known_failure_signatures(err_log), _opcua_err_log_tail(port, log_suffix=log_suffix)


def _matching_retry_signature(signatures: list[str]) -> str | None:
    haystack = "\n".join(signatures).lower()
    for trigger in SIMULATOR_RETRY_TRIGGERS:
        if trigger.lower() in haystack:
            return trigger
    return None


def _record_simulator_launch_note(note: str) -> None:
    _SIMULATOR_LAUNCH_NOTES.append(note)


def _consume_simulator_launch_notes() -> list[str]:
    notes = list(_SIMULATOR_LAUNCH_NOTES)
    _SIMULATOR_LAUNCH_NOTES.clear()
    return notes


def _with_simulator_launch_notes(result: StageResult) -> StageResult:
    result.notes.extend(_consume_simulator_launch_notes())
    return result


def _record_simulator_launch_retry_event(*, stage: str, port: int, signature: str, attempts: int) -> None:
    payload = {
        "event": "simulator_launch_retry",
        "stage": stage,
        "port": port,
        "signature": signature,
        "attempts": attempts,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    _STATE_DIR.mkdir(parents=True, exist_ok=True)
    with _TIMING_HISTORY.open("a", encoding="utf-8") as history:
        history.write(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n")


def _absolute_path_text(path: Path) -> str:
    return os.fspath(path if path.is_absolute() else path.resolve())


def _short_windows_simulator_root() -> Path:
    system_drive = os.getenv("SystemDrive", "C:")
    return Path(f"{system_drive.rstrip(':\\\\')}:\\") / "ijt-sim"


def _simulator_instance_dir(port: int) -> Path:
    """Return a short per-port simulator copy directory.

    The Windows simulator creates PKI certificate filenames up to roughly 110
    chars long and rejects install roots above its own 145-char safety
    threshold. GitHub-hosted Windows checkouts are long, so runner-owned
    simulator copies must live under a short temp root, not inside the repo.
    """
    configured_root = os.getenv(_SIMULATOR_INSTANCE_ROOT_ENV)
    if configured_root:
        return Path(configured_root) / str(port)

    base_root = Path(os.getenv("RUNNER_TEMP") or tempfile.gettempdir()) / "ijt-sim"
    candidate = base_root / str(port)
    if IS_WINDOWS and len(_absolute_path_text(candidate)) > _MAX_SIMULATOR_INSTANCE_PATH:
        candidate = _short_windows_simulator_root() / str(port)
    return candidate


def _start_process_with_opcua_logs(
    command: list[str], *, cwd: Path, port: int, log_suffix: str | None = None
) -> subprocess.Popen:
    """Start an OPC UA simulator process and capture its output by port."""
    out_log, err_log = _opcua_server_log_paths(port, log_suffix=log_suffix)
    out_log.parent.mkdir(parents=True, exist_ok=True)
    out_file = out_log.open("ab")
    err_file = err_log.open("ab")
    try:
        return subprocess.Popen(
            command,
            stdout=out_file,
            stderr=err_file,
            stdin=subprocess.DEVNULL,
            cwd=str(cwd),
        )
    finally:
        out_file.close()
        err_file.close()


def _launch_simulator_instance(port: int, exe: str, *, log_suffix: str | None = None) -> _OpcuaServerInstance | None:
    """Copy the binary dir to a temp location, patch the port config, and launch.

    Returns an owned process/temp-dir pair on success, or None on failure.
    """
    exe_path = Path(exe)
    if not exe_path.exists():
        _warn(f"Binary not found: {exe}")
        return None

    src_dir = exe_path.parent
    tmp_dir = _simulator_instance_dir(port)
    tmp_dir_text = _absolute_path_text(tmp_dir)
    if IS_WINDOWS and len(tmp_dir_text) > _MAX_SIMULATOR_INSTANCE_PATH:
        _warn(
            f"Simulator temp path is too long for Windows certificate generation "
            f"({len(tmp_dir_text)} > {_MAX_SIMULATOR_INSTANCE_PATH}): {tmp_dir_text}"
        )
        return None

    def warn_failure(message: str) -> str | None:
        signatures, tail = _simulator_failure_details(port, log_suffix=log_suffix)
        retry_signature = _matching_retry_signature(signatures)
        detail_parts = []
        if signatures:
            detail_parts.append("err-log signature(s): " + " | ".join(signatures))
        if tail:
            detail_parts.append("err-log tail (last 40 lines):\n" + tail)
        full_message = f"{message}; {_opcua_server_log_hint(port, log_suffix=log_suffix)}"
        if detail_parts:
            full_message += "; " + "; ".join(detail_parts)
        _warn(full_message)
        _record_simulator_launch_note(full_message)
        return retry_signature

    def cleanup_attempt(proc: subprocess.Popen | None) -> None:
        if proc is not None and proc.poll() is None:
            _terminate_owned_process(proc)
        shutil.rmtree(tmp_dir, ignore_errors=True)

    for attempt in range(1, MAX_SIMULATOR_LAUNCH_ATTEMPTS + 1):
        proc: subprocess.Popen | None = None
        _info(
            f"[server] Launching simulator on port {port} "
            f"(attempt {attempt}/{MAX_SIMULATOR_LAUNCH_ATTEMPTS}, copied to {tmp_dir})"
        )
        try:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            shutil.copytree(src_dir, tmp_dir)
        except OSError as exc:
            _warn(f"Failed to copy binary dir: {exc}")
            shutil.rmtree(tmp_dir, ignore_errors=True)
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
                _warn(f"Failed to patch server_configuration.json: {exc}")
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return None

        launch_exe = tmp_dir / exe_path.name
        if not IS_WINDOWS:
            try:
                os.chmod(launch_exe, launch_exe.stat().st_mode | 0o111)
            except OSError as exc:
                _warn(f"Failed to mark simulator executable: {exc}")
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return None

        try:
            if log_suffix is not None:
                proc = _start_process_with_opcua_logs([str(launch_exe)], cwd=tmp_dir, port=port, log_suffix=log_suffix)
            else:
                proc = _start_process_with_opcua_logs([str(launch_exe)], cwd=tmp_dir, port=port)
        except OSError as exc:
            retry_signature = warn_failure(f"Failed to launch binary: {exc}")
            cleanup_attempt(proc)
            if retry_signature and attempt < MAX_SIMULATOR_LAUNCH_ATTEMPTS:
                retry_note = (
                    f"simulator-launch-retry: attempt={attempt}/{MAX_SIMULATOR_LAUNCH_ATTEMPTS} "
                    f"signature={retry_signature}"
                )
                _warn(retry_note)
                _record_simulator_launch_note(retry_note)
                _record_simulator_launch_retry_event(
                    stage="launch", port=port, signature=retry_signature, attempts=attempt
                )
                time.sleep(2.0)
                continue
            return None

        _info(f"Waiting up to 30s for port {port} ...")
        for _ in range(30):
            exit_code = proc.poll()
            if exit_code is not None:
                retry_signature = warn_failure(f"Binary exited with code {exit_code} before OPC UA readiness")
                shutil.rmtree(tmp_dir, ignore_errors=True)
                if retry_signature and attempt < MAX_SIMULATOR_LAUNCH_ATTEMPTS:
                    retry_note = (
                        f"simulator-launch-retry: attempt={attempt}/{MAX_SIMULATOR_LAUNCH_ATTEMPTS} "
                        f"signature={retry_signature}"
                    )
                    _warn(retry_note)
                    _record_simulator_launch_note(retry_note)
                    _record_simulator_launch_retry_event(
                        stage="launch", port=port, signature=retry_signature, attempts=attempt
                    )
                    time.sleep(2.0)
                    break
                return None
            if _port_open("localhost", port, timeout=1.0):
                endpoint = _default_opcua_endpoint(port)
                probe_error = _probe_opcua_protocol(endpoint)
                if probe_error is not None:
                    exit_code = proc.poll()
                    exit_note = "" if exit_code is None else f"; process exit={exit_code}"
                    retry_signature = warn_failure(
                        f"OPC UA server port {port} opened, but protocol readiness failed: {probe_error}{exit_note}"
                    )
                    cleanup_attempt(proc)
                    if retry_signature and attempt < MAX_SIMULATOR_LAUNCH_ATTEMPTS:
                        retry_note = (
                            f"simulator-launch-retry: attempt={attempt}/{MAX_SIMULATOR_LAUNCH_ATTEMPTS} "
                            f"signature={retry_signature}"
                        )
                        _warn(retry_note)
                        _record_simulator_launch_note(retry_note)
                        _record_simulator_launch_retry_event(
                            stage="launch", port=port, signature=retry_signature, attempts=attempt
                        )
                        time.sleep(2.0)
                        break
                    return None
                _ok(f"OPC UA server ready on :{port}")
                return _OpcuaServerInstance(port=port, proc=proc, tmp_dir=tmp_dir)
            time.sleep(1)
        else:
            retry_signature = warn_failure(f"Binary did not open port {port} within 30s")
            cleanup_attempt(proc)
            if retry_signature and attempt < MAX_SIMULATOR_LAUNCH_ATTEMPTS:
                retry_note = (
                    f"simulator-launch-retry: attempt={attempt}/{MAX_SIMULATOR_LAUNCH_ATTEMPTS} "
                    f"signature={retry_signature}"
                )
                _warn(retry_note)
                _record_simulator_launch_note(retry_note)
                _record_simulator_launch_retry_event(
                    stage="launch", port=port, signature=retry_signature, attempts=attempt
                )
                time.sleep(2.0)
                continue
            return None

    return None


def _launch_simulator_on_port(port: int, exe: str) -> subprocess.Popen | None:
    """Launch one simulator and bind it to the legacy single-server globals."""
    global _server_tmp_dir

    instance = _launch_simulator_instance(port, exe)
    if instance is None:
        return None
    _set_opcua_test_endpoint(port)
    _set_opcua_prestarted_port(port)
    _server_tmp_dir = instance.tmp_dir
    return instance.proc


def _stop_opcua_server_instance(instance: _OpcuaServerInstance) -> None:
    if instance.proc is not None:
        poll = getattr(instance.proc, "poll", None)
        if not callable(poll) or poll() is None:
            instance.proc.terminate()
            try:
                instance.proc.wait(timeout=10)
            except Exception:
                instance.proc.kill()
    shutil.rmtree(instance.tmp_dir, ignore_errors=True) if instance.tmp_dir else None


def _proc_exit_code(proc: object) -> int | None:
    """Return process exit code when exited, tolerating lightweight test fakes."""
    poll = getattr(proc, "poll", None)
    if not callable(poll):
        return None
    poll_code = poll()
    if poll_code is None:
        return None
    returncode = getattr(proc, "returncode", None)
    return poll_code if returncode is None else returncode


def _simulator_process_exited(instance: _OpcuaServerInstance) -> bool:
    """Return whether an owned simulator exited, tolerating lightweight test fakes."""
    return _proc_exit_code(instance.proc) is not None


def _watch_owned_simulators(
    servers: list[_OpcuaServerInstance],
    executable: str,
    stop_event: threading.Event,
    servers_lock: threading.Lock,
    unexpected_exits: list[str] | None = None,
    seen_dead: list[object] | None = None,
) -> None:
    """Restart worker simulators that exit while Playwright is still running."""
    restart_counts: dict[int, int] = {}
    if seen_dead is None:
        seen_dead = []
    while not stop_event.wait(0.5):
        for index in range(len(servers)):
            with servers_lock:
                instance = servers[index]
            exit_code = _proc_exit_code(instance.proc)
            if exit_code is None:
                continue

            is_new_exit = False
            note = ""
            with servers_lock:
                if not any(existing is instance.proc for existing in seen_dead):
                    seen_dead.append(instance.proc)
                    is_new_exit = True
                    note = f"OPC UA worker on port {instance.port} exited unexpectedly with code {exit_code}"
                    if unexpected_exits is not None:
                        unexpected_exits.append(note)
            if is_new_exit:
                _warn(note)
                _record_simulator_launch_note(note)

            _stop_opcua_server_instance(instance)
            if stop_event.is_set():
                return

            restart_number = restart_counts.get(instance.port, 0) + 1
            restart_counts[instance.port] = restart_number
            log_suffix = f"-restart-{restart_number}"
            restart_note = f"Restarting OPC UA worker on port {instance.port} with log suffix {log_suffix}"
            _warn(restart_note)
            _record_simulator_launch_note(restart_note)
            replacement = _launch_simulator_instance(instance.port, executable, log_suffix=log_suffix)
            if replacement is None:
                failure = f"OPC UA worker on port {instance.port} could not be restarted"
                _warn(failure)
                _record_simulator_launch_note(failure)
                stop_event.wait(2.0)
                continue
            with servers_lock:
                servers[index] = replacement


def _find_simulator_executable() -> str | None:
    exe = os.getenv("OPCUA_SIMULATOR_EXE")
    if exe:
        return exe
    # Extract first (same order as root/other clients) so a stamp-stale or
    # incomplete folder is refreshed before well-known path lookup.
    extract = import_simulator_extract(_SHARED_SCRIPTS_DIR)
    if extract is None:
        _info(
            "[server] Shared simulator_extract unavailable (scripts/simulator_extract.py absent); "
            "set OPCUA_SIMULATOR_EXE or use a full IJT clone for auto-extract"
        )
    else:
        ready = extract.ensure_present_simulator_packages(_SERVER_COMPOSE_DIR)
        if not ready:
            _info("[server] No simulator package prepared from present ZIPs")
    for candidate in _WELL_KNOWN_SIMULATOR_PATHS:
        if candidate.exists():
            return str(candidate)
    return None


def _maybe_start_opcua_server() -> tuple[bool, bool, subprocess.Popen | None]:
    """Start the OPC UA server if the target port is not yet open.

    Returns *(started_by_us, port_open, proc)*.
    *started_by_us* is True when this call launched the server.
    *proc* is the Popen handle if a binary was started (None for Docker).
    """
    # If user explicitly set the endpoint, don't auto-launch
    if os.getenv("OPCUA_TEST_ENDPOINT") or os.getenv("OPCUA_SERVER_URL"):
        os.environ.pop(_OPCUA_PRESTARTED_PORT_ENV, None)
        port = _opcua_server_port()
        endpoint = os.getenv("OPCUA_TEST_ENDPOINT") or os.getenv("OPCUA_SERVER_URL") or ""
        os.environ.setdefault("OPCUA_TEST_ENDPOINT", endpoint)
        host, srv_port = _parse_opcua_host_port(endpoint)
        open_ = _port_open(host, srv_port)
        if open_:
            probe_error = _probe_opcua_protocol(endpoint, attempts=1)
            if probe_error is not None:
                _warn(f"OPC UA endpoint {endpoint} has an open TCP port but failed protocol readiness: {probe_error}")
                return False, False, None
        return False, open_, None

    port = _opcua_server_port()
    if _port_open("localhost", port):
        os.environ.pop(_OPCUA_PRESTARTED_PORT_ENV, None)
        _info(f"OPC UA server already listening on port {port}")
        endpoint = _default_opcua_endpoint(port)
        probe_error = _probe_opcua_protocol(endpoint, attempts=1)
        if probe_error is not None:
            _warn(f"OPC UA server port {port} is open but protocol readiness failed: {probe_error}")
            return False, False, None
        _set_opcua_test_endpoint(port)
        return False, True, None

    # Try binary launch first
    exe = _find_simulator_executable()

    if exe:
        proc = _launch_simulator_on_port(port, exe)
        if proc is not None:
            return True, True, proc

    # Fall back to Docker
    docker = shutil.which("docker") or shutil.which("docker.exe")
    if not docker or not _docker_available():
        _warn("Docker unavailable — cannot auto-launch OPC UA server")
        return False, False, None

    compose_dir = _SERVER_COMPOSE_DIR
    if not compose_dir.exists():
        _warn(f"OPC UA server compose dir not found: {compose_dir}")
        return False, False, None

    _info(f"Launching OPC UA Docker server from {compose_dir}")
    rc = _run(
        [
            docker,
            "compose",
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "120",
        ],
        cwd=compose_dir,
        label="docker compose up -d --wait  (OPC UA server)",
        # Outer timeout = compose --wait-timeout budget (120s) + 60s slack
        # for docker CLI / daemon / image pull I/O. ``--wait-timeout`` only
        # bounds the healthcheck poll itself, not the docker engine.
        timeout=120 + 60,
    )
    if rc != 0:
        _warn("docker compose up failed for OPC UA server")
        _capture_compose_failure_logs(
            compose_dir,
            service="opcua-server",
            docker=docker,
            label="opcua-server-compose-up",
        )
        return True, False, None

    # docker compose --wait blocked until the OPC UA server compose healthcheck
    # (nc -z on the OPC UA port) passed. Re-verify protocol readiness because
    # the healthcheck only proves TCP-port liveness, not OPC UA handshake.
    endpoint = _default_opcua_endpoint(port)
    probe_error = _probe_opcua_protocol(endpoint)
    if probe_error is not None:
        _warn(f"OPC UA Docker server port {port} healthchecked, but protocol readiness failed: {probe_error}")
        _stop_opcua_server(None)
        return True, False, None
    _ok(f"OPC UA server ready on :{port}")
    _set_opcua_test_endpoint(port)
    _set_opcua_prestarted_port(port)
    return True, True, None


def _stop_opcua_server(proc: subprocess.Popen | None = None) -> None:
    global _server_tmp_dir
    _clear_opcua_runner_env()
    if proc is not None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        shutil.rmtree(_server_tmp_dir, ignore_errors=True) if _server_tmp_dir else None
        _server_tmp_dir = None
        return
    docker = shutil.which("docker") or shutil.which("docker.exe")
    if docker and _SERVER_COMPOSE_DIR.exists():
        _run([docker, "compose", "down"], cwd=_SERVER_COMPOSE_DIR, label="docker compose down  (OPC UA server)")


def _stage_python_integration(
    python: Path,
    *,
    prestarted: tuple[bool, bool, subprocess.Popen | None] | None = None,
) -> StageResult:
    """Phase 2 — run integration tests against a live OPC UA server.

    Auto-launches the Docker server if the port is not yet open and Docker
    is available.  Always tears down any container it started.

    If *prestarted* is provided (a tuple from ``_maybe_start_opcua_server``),
    this function uses it instead of calling ``_maybe_start_opcua_server`` again —
    the caller owns the server lifecycle and is responsible for teardown.
    """
    _banner("STAGE 4b  Python integration tests (Phase 2 — live OPC UA)")
    t0 = time.monotonic()
    results_dir = _RESULTS_DIR
    results_dir.mkdir(parents=True, exist_ok=True)

    if prestarted is not None:
        # Server lifecycle is owned by caller — do NOT stop on exit
        started, port_open, server_proc = False, prestarted[1], prestarted[2]
    else:
        started, port_open, server_proc = _maybe_start_opcua_server()
    try:
        if not port_open:
            _skip("OPC UA server unreachable — skipping integration tests")
            return StageResult("python-integration", 0, skipped=True, notes=["OPC UA server not available"])
        junit_xml = results_dir / "pytest-integration.xml"
        junit_xml.unlink(missing_ok=True)
        rc = _run(
            [
                python,
                "-m",
                "pytest",
                "tests/python/integration/",
                "-v",
                "--tb=short",
                "--no-header",
                f"--junitxml={junit_xml}",
            ],
            label="pytest integration",
        )
        return _finalize_junit_stage("python-integration", rc, junit_xml, time.monotonic() - t0)
    finally:
        if started:
            _stop_opcua_server(server_proc)


def _run_with_owned_services(
    *,
    python: Path,
    name: str,
    need_ws: bool,
    ws_url: str,
    stage: Callable[[], StageResult],
) -> StageResult:
    """Run one live stage with an OPC UA server and optional WS backend owned here."""
    if not os.getenv("OPCUA_TEST_ENDPOINT") and not os.getenv("OPCUA_SERVER_URL"):
        opcua_port = _opcua_server_port()
        if _port_open("localhost", opcua_port, timeout=1.0):
            return StageResult(name, 1, notes=[f"OPC UA port {opcua_port} is already in use"])

    if need_ws:
        ws_host, ws_port = _parse_ws_host_port(ws_url)
        if _port_open(ws_host, ws_port, timeout=1.0):
            return StageResult(name, 1, notes=[f"WebSocket port {ws_port} is already in use"])

    srv_started, srv_open, srv_proc = _maybe_start_opcua_server()
    ws_started = False
    ws_proc: subprocess.Popen | None = None
    try:
        if not srv_open:
            return _with_simulator_launch_notes(StageResult(name, 1, notes=["OPC UA server not available"]))

        if need_ws:
            ws_host, ws_port = _parse_ws_host_port(ws_url)
            ws_started, ws_ready, ws_proc = _maybe_start_websocket_backend(
                python,
                ws_host,
                ws_port,
                runtime_resources_dir=_RESULTS_DIR / f"runtime-resources-{ws_port}",
            )
            if not ws_ready:
                return _with_simulator_launch_notes(StageResult(name, 1, notes=["WebSocket backend not reachable"]))

        stage_result = stage()
        if srv_started and srv_proc is not None:
            exit_code = _proc_exit_code(srv_proc)
            if exit_code is not None:
                crash_note = f"OPC UA server exited unexpectedly with code {exit_code}"
                _warn(crash_note)
                _record_simulator_launch_note(crash_note)
                if stage_result.rc in (0, -1):
                    stage_result.rc = 1
        return _with_simulator_launch_notes(stage_result)
    finally:
        if ws_started:
            _stop_websocket_backend(ws_proc)
        if srv_started:
            _stop_opcua_server(srv_proc)


def _run_playwright_features_with_owned_pool_once(
    *,
    python: Path,
    name: str,
    ws_url: str,
    ui_url: str,
    workers: int,
) -> StageResult:
    """Run Playwright feature specs once against one owned backend/server pair per worker."""
    workers = max(1, workers)
    if workers == 1 or os.getenv("OPCUA_TEST_ENDPOINT") or os.getenv("OPCUA_SERVER_URL"):
        return _run_with_owned_services(
            python=python,
            name=name,
            need_ws=True,
            ws_url=ws_url,
            stage=lambda: _stage_playwright_features(ws_url, ui_url, workers=1),
        )

    ws_host, ws_base_port = _parse_ws_host_port(ws_url)
    if not _local_host(ws_host):
        return StageResult(name, 1, notes=[f"Cannot auto-start non-local WebSocket backend at {ws_host}"])

    opcua_base_port = _opcua_server_port()
    blocked_ports: list[str] = []
    for index in range(workers):
        opcua_port = opcua_base_port + index
        ws_port = ws_base_port + index
        if _port_open("localhost", opcua_port, timeout=1.0):
            blocked_ports.append(f"OPC UA {opcua_port}")
        if _port_open(ws_host, ws_port, timeout=1.0):
            blocked_ports.append(f"WS {ws_port}")
    if blocked_ports:
        return StageResult(name, 1, notes=["Worker pool ports already in use: " + ", ".join(blocked_ports)])

    exe = _find_simulator_executable()
    if not exe:
        return StageResult(name, 1, notes=["OPC UA simulator binary not found for worker pool"])

    servers: list[_OpcuaServerInstance] = []
    ws_procs: list[subprocess.Popen | None] = []
    simulator_watch_stop = threading.Event()
    simulator_servers_lock = threading.Lock()
    unexpected_simulator_exits: list[str] = []
    seen_dead_simulators: list[object] = []
    simulator_watch_thread: threading.Thread | None = None
    try:
        for index in range(workers):
            opcua_port = opcua_base_port + index
            instance = _launch_simulator_instance(opcua_port, exe)
            if instance is None:
                return _with_simulator_launch_notes(
                    StageResult(name, 1, notes=[f"OPC UA worker {index} failed to start on port {opcua_port}"])
                )
            servers.append(instance)

        for index in range(workers):
            ws_port = ws_base_port + index
            opcua_endpoint = f"opc.tcp://localhost:{opcua_base_port + index}"
            started, ready, proc = _maybe_start_websocket_backend(
                python,
                ws_host,
                ws_port,
                opcua_endpoint=opcua_endpoint,
                log_name=f"websocket-backend-{ws_port}.log",
                runtime_resources_dir=_RESULTS_DIR / f"runtime-resources-{ws_port}",
            )
            if not started or not ready:
                return StageResult(name, 1, notes=[f"WebSocket worker {index} failed to start on port {ws_port}"])
            ws_procs.append(proc)

        simulator_watch_thread = threading.Thread(
            target=_watch_owned_simulators,
            args=(
                servers,
                exe,
                simulator_watch_stop,
                simulator_servers_lock,
                unexpected_simulator_exits,
                seen_dead_simulators,
            ),
            name="ijt-playwright-simulator-watchdog",
            daemon=True,
        )
        simulator_watch_thread.start()

        stage_result = _stage_playwright_features(
            ws_url,
            ui_url,
            workers=workers,
            extra_env={
                "OPCUA_TEST_ENDPOINT": f"opc.tcp://localhost:{opcua_base_port}",
                "IJT_E2E_BACKEND_WORKERS": str(workers),
            },
        )
        simulator_watch_stop.set()
        simulator_watch_thread.join()
        with simulator_servers_lock:
            owned_servers = list(servers)
        for instance in owned_servers:
            exit_code = _proc_exit_code(instance.proc)
            if exit_code is None:
                continue
            is_new_exit = False
            note = ""
            with simulator_servers_lock:
                if not any(existing is instance.proc for existing in seen_dead_simulators):
                    seen_dead_simulators.append(instance.proc)
                    is_new_exit = True
                    note = f"OPC UA worker on port {instance.port} exited unexpectedly with code {exit_code}"
                    unexpected_simulator_exits.append(note)
            if is_new_exit:
                _warn(note)
                _record_simulator_launch_note(note)
        result = _with_simulator_launch_notes(stage_result)
        with simulator_servers_lock:
            recorded_exits = list(unexpected_simulator_exits)
        if recorded_exits:
            if result.rc in (0, -1):
                result.rc = 1
            for exit_note in recorded_exits:
                if exit_note not in result.notes:
                    result.notes.append(exit_note)
        return result
    finally:
        simulator_watch_stop.set()
        if simulator_watch_thread is not None:
            simulator_watch_thread.join()
        for proc in reversed(ws_procs):
            _stop_websocket_backend(proc)
        with simulator_servers_lock:
            owned_servers = list(servers)
        for instance in reversed(owned_servers):
            _stop_opcua_server_instance(instance)


def _run_playwright_features_with_owned_pool(
    *,
    python: Path,
    name: str,
    ws_url: str,
    ui_url: str,
    workers: int,
) -> StageResult:
    """Run feature specs with safe CI parallelism and a timeout-only fallback.

    CI already shards this suite at the workflow matrix level, so the CI default
    is one Playwright worker per shard. Local multi-worker runs remain available.
    If a multi-worker run times out, retry once with a fresh single-worker
    service pair; assertion failures are returned immediately and never hidden.
    """
    workers = max(1, workers)
    result = _run_playwright_features_with_owned_pool_once(
        python=python,
        name=name,
        ws_url=ws_url,
        ui_url=ui_url,
        workers=workers,
    )
    if workers <= 1 or result.rc != -1:
        return result

    retry = _run_playwright_features_with_owned_pool_once(
        python=python,
        name=name,
        ws_url=ws_url,
        ui_url=ui_url,
        workers=1,
    )
    retry.notes.insert(0, f"Retried with 1 Playwright worker after {workers}-worker timeout")
    if result.notes:
        retry.notes.extend(f"First attempt: {note}" for note in result.notes)
    return retry


# ---------------------------------------------------------------------------
# Docker helpers
# ---------------------------------------------------------------------------
def _docker_available() -> bool:
    """Return True if the Docker daemon is reachable via the active context."""
    _DOCKER_PROBE_DIAG.daemon = None
    docker = shutil.which("docker") or shutil.which("docker.exe")
    if not docker:
        return False
    last_diag: str | None = None
    for attempt in range(1, _DOCKER_PROBE_ATTEMPTS + 1):
        try:
            r = subprocess.run(
                [docker, "info"],
                capture_output=True,
                text=True,
                check=False,
                timeout=_DOCKER_PROBE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            last_diag = (
                f"docker info timed out after {_DOCKER_PROBE_TIMEOUT_SECONDS}s "
                f"(attempt {attempt}/{_DOCKER_PROBE_ATTEMPTS})"
            )
        except OSError as exc:
            last_diag = f"docker info OS error: {exc}"
        else:
            if r.returncode == 0:
                return True
            snippet = _summarize_subprocess_error(r)
            last_diag = (
                f"docker info exited {r.returncode}: {snippet}" if snippet else f"docker info exited {r.returncode}"
            )
        if attempt < _DOCKER_PROBE_ATTEMPTS:
            time.sleep(0.5 * attempt)
    _DOCKER_PROBE_DIAG.daemon = last_diag
    return False


def _docker_skip_reason() -> str:
    """Return an actionable message explaining why Docker is unavailable."""
    docker = shutil.which("docker") or shutil.which("docker.exe")
    if not docker:
        return "docker not in PATH — install Docker Desktop (Windows/Mac) or 'sudo apt install docker.io' (Linux)"
    diag = getattr(_DOCKER_PROBE_DIAG, "daemon", None)
    suffix = f" ({diag})" if diag else ""
    # docker binary exists but daemon not responding
    if sys.platform == "win32":
        return (
            "Docker daemon not running — start Docker Desktop, wait for the whale icon in the system tray, then re-run"
            + suffix
        )
    if sys.platform == "darwin":
        return "Docker daemon not running — start Docker Desktop for Mac or run: open -a Docker" + suffix
    return "Docker daemon not running — run: sudo systemctl start docker  (or: sudo service docker start)" + suffix


# Keep lockstep with integration.yml webclient-docker and ci.yml docker-smoke
# in-image steps (tests/test_docker_context_contract.py enforces).
_DOCKER_UNIT_PYTEST_PATH = "tests/python/unit/"
_DOCKER_UNIT_PYTEST_MARKER = "not checkout_hygiene"
_DOCKER_UNIT_VITEST_CMD = (
    "npx",
    "vitest",
    "run",
    "--reporter=default",
    "--reporter=junit",
    "--outputFile.junit=/out/vitest.xml",
    # Image vitest.config.mjs also caps workers; keep an explicit ceiling for
    # GHA hosts that otherwise spawn one worker per test file.
    "--maxWorkers=4",
)


def _stage_docker_unit() -> StageResult:
    """Build ``--target test`` and run Python + JS unit tests inside the image.

    Mirrors System Tests ``webclient-docker`` (pytest + vitest) so host-only
    ``web-client-static-*`` cannot green-pass packaging-only failures (e.g. unused
    globals in vendored ``/app/scripts/*.py``).
    """
    _banner("STAGE 8a  Docker unit (build --target test + in-image pytest + vitest)")
    t0 = time.monotonic()
    _cleanup_caches(ROOT)
    docker = shutil.which("docker") or shutil.which("docker.exe")
    if not docker:
        return StageResult("docker-unit", 0, skipped=True, notes=["docker not in PATH"])

    docker_lock = _REPO_ROOT / "tmp" / "docker-cli.lock"
    lock_timeout = float(_DOCKER_BUILD_TIMEOUT + 1200)
    try:
        with preparation_lock(docker_lock, timeout=lock_timeout):
            linux_skip = _docker_linux_engine_skip_note(docker)
            if linux_skip:
                return StageResult("docker-unit", 0, skipped=True, notes=[linux_skip])
            return _docker_unit_under_lock(docker, t0)
    except RuntimeError as exc:
        return StageResult(
            "docker-unit",
            1,
            duration=time.monotonic() - t0,
            notes=[f"docker CLI lock unavailable: {exc}"],
        )


def _docker_unit_under_lock(docker: str, t0: float) -> StageResult:
    """Build/test-image path executed while holding the shared Docker CLI lock."""
    image = "ijt_web_client:test"
    dockerfile = ROOT.relative_to(_REPO_ROOT) / "Dockerfile"
    build_env = {**os.environ, "DOCKER_BUILDKIT": "1"}
    build_cmd = [
        docker,
        "build",
        "--target",
        "test",
        "-t",
        image,
        "-f",
        str(dockerfile),
        ".",
    ]
    rc = _run_docker_cli_with_retry(
        build_cmd,
        label="docker build --target test (BuildKit)",
        cwd=_REPO_ROOT,
        env=build_env,
        timeout=_DOCKER_BUILD_TIMEOUT,
    )
    if rc != 0:
        return StageResult(
            "docker-unit",
            rc,
            duration=time.monotonic() - t0,
            notes=["docker build --target test failed"],
        )

    results_dir = _RESULTS_DIR / "docker-unit"
    results_dir.mkdir(parents=True, exist_ok=True)
    out_mount = str(results_dir.resolve())
    notes = [f"image={image}"]

    pytest_xml = results_dir / "pytest-unit.xml"
    pytest_xml.unlink(missing_ok=True)
    # Match integration.yml / ci.yml webclient-docker pytest invocation.
    run_pytest = [
        docker,
        "run",
        "--rm",
        "-e",
        "IS_DOCKER=true",
        "-v",
        f"{out_mount}:/out",
        image,
        "python",
        "-m",
        "pytest",
        _DOCKER_UNIT_PYTEST_PATH,
        "-m",
        _DOCKER_UNIT_PYTEST_MARKER,
        "-q",
        "--tb=short",
        "--no-header",
        "--junitxml=/out/pytest-unit.xml",
    ]
    rc = _run_docker_cli_with_retry(
        run_pytest,
        label="docker run pytest unit (test image)",
        cwd=ROOT,
        timeout=900,
    )
    notes.append("junit=pytest-unit.xml")
    if rc != 0:
        notes.append("in-image Python unit failed (System Tests / CI docker-smoke parity)")
        return StageResult("docker-unit", rc, duration=time.monotonic() - t0, notes=notes)
    py_check = _finalize_junit_stage(
        "docker-unit",
        rc,
        pytest_xml,
        time.monotonic() - t0,
        notes=notes,
        label="in-image pytest",
    )
    if py_check.rc != 0 or py_check.skipped:
        return py_check

    vitest_xml = results_dir / "vitest.xml"
    vitest_xml.unlink(missing_ok=True)
    run_vitest = [
        docker,
        "run",
        "--rm",
        "-e",
        "IS_DOCKER=true",
        "-v",
        f"{out_mount}:/out",
        image,
        *_DOCKER_UNIT_VITEST_CMD,
    ]
    rc = _run_docker_cli_with_retry(
        run_vitest,
        label="docker run vitest (test image)",
        cwd=ROOT,
        timeout=900,
    )
    notes.append("junit=vitest.xml")
    if rc != 0:
        notes.append("in-image vitest failed (System Tests / CI docker-smoke parity)")
        return StageResult("docker-unit", rc, duration=time.monotonic() - t0, notes=notes)
    return _finalize_junit_stage(
        "docker-unit",
        rc,
        vitest_xml,
        time.monotonic() - t0,
        notes=notes,
        label="in-image vitest",
    )


def _stage_docker_smoke() -> StageResult:
    """Build the production image, start its immutable smoke stack, and verify readiness."""
    _banner("STAGE 8b  Docker smoke (build + compose up + readiness + down)")
    t0 = time.monotonic()
    # Pytest on Windows can leave transient "pytest-cache-files-*" directories
    # that intermittently block Docker build context packing.
    _cleanup_caches(ROOT)
    docker = shutil.which("docker") or shutil.which("docker.exe")
    if not docker:
        return StageResult("docker-smoke", 0, skipped=True, notes=["docker not in PATH"])
    smoke_compose_file = ROOT / "docker-compose.smoke.yml"
    if not smoke_compose_file.is_file():
        return StageResult(
            "docker-smoke",
            1,
            duration=time.monotonic() - t0,
            notes=[f"missing smoke compose file: {smoke_compose_file.name}"],
        )

    # Shared with root-runner server-linux-package-smoke so parallel Phase 2
    # Docker suites do not race Docker Desktop's contexts/meta/*.json on Windows.
    docker_lock = _REPO_ROOT / "tmp" / "docker-cli.lock"
    lock_timeout = float(_DOCKER_BUILD_TIMEOUT + COMPOSE_WAIT_TIMEOUT_WARM_SECONDS + 180)
    try:
        with preparation_lock(docker_lock, timeout=lock_timeout):
            linux_skip = _docker_linux_engine_skip_note(docker)
            if linux_skip:
                return StageResult("docker-smoke", 0, skipped=True, notes=[linux_skip])
            return _docker_smoke_under_lock(docker, smoke_compose_file, t0)
    except RuntimeError as exc:
        return StageResult(
            "docker-smoke",
            1,
            duration=time.monotonic() - t0,
            notes=[f"docker CLI lock unavailable: {exc}"],
        )


def _docker_smoke_under_lock(docker: str, smoke_compose_file: Path, t0: float) -> StageResult:
    """Build/compose/readiness path executed while holding the shared Docker CLI lock."""
    compose_cmd = [docker, "compose", "-f", str(smoke_compose_file)]
    compose_project = _compose_project_name()
    compose_env = {"COMPOSE_PROJECT_NAME": compose_project}

    # Native BuildKit layer reuse is local and automatic. Do not pass a bare
    # --cache-from image: BuildKit treats it as a registry cache and may contact
    # Docker Hub even when an image with that name exists locally.
    build_env = {**os.environ, "DOCKER_BUILDKIT": "1"}
    _info("Docker cache: local BuildKit layers (no registry cache dependency)")
    build_cmd = [
        docker,
        "build",
        "-t",
        "ijt_web_client:latest",
        "-f",
        str(ROOT.relative_to(_REPO_ROOT) / "Dockerfile"),
        ".",
    ]
    rc = _run_docker_cli_with_retry(
        build_cmd,
        label="docker build (BuildKit)",
        cwd=_REPO_ROOT,
        env=build_env,
        timeout=_DOCKER_BUILD_TIMEOUT,
    )
    if rc != 0:
        return StageResult("docker-smoke", rc, duration=time.monotonic() - t0, notes=["docker build failed"])

    # Choose host ports for the Compose stack that don't conflict with services
    # already running from parallel test suites (e.g. the WS backend that lives
    # on the default port 8001 throughout the live-test phase).
    # The smoke compose file deliberately has no build section, bind mount, or
    # setup override. It validates exactly the immutable image built above.
    http_port = (
        _DOCKER_HTTP_PORT
        if not _port_open("127.0.0.1", _DOCKER_HTTP_PORT, timeout=0.3)
        else _find_free_port(_DOCKER_HTTP_PORT + 1000)
    )
    ws_port = (
        _DOCKER_WS_PORT
        if not _port_open("127.0.0.1", _DOCKER_WS_PORT, timeout=0.3)
        else _find_free_port(_DOCKER_WS_PORT + 1000)
    )
    compose_env = {
        **compose_env,
        "WEB_CLIENT_HTTP_PORT": str(http_port),
        "WEB_CLIENT_WS_PORT": str(ws_port),
    }
    rc = _run_docker_cli_with_retry(
        compose_cmd
        + [
            "up",
            "-d",
            "--no-build",
            "--wait",
            "--wait-timeout",
            str(COMPOSE_WAIT_TIMEOUT_WARM_SECONDS),
        ],
        label="docker compose up -d --wait",
        # Outer subprocess timeout: see _start_opcua_docker_server above. We
        # bound the whole compose-up call to (--wait-timeout + 60s docker
        # slack) so a hung daemon or pull cannot freeze docker-smoke.
        cwd=ROOT,
        env=compose_env,
        timeout=COMPOSE_WAIT_TIMEOUT_WARM_SECONDS + 60,
    )
    if rc != 0:
        _capture_compose_failure_logs(
            ROOT,
            service="ijt_web_client",
            docker=compose_cmd[0],
            label="ijt-web-compose-up",
            project=compose_project,
        )
        _run(compose_cmd + ["down", "-v"], label="docker compose down -v", env=compose_env)
        return StageResult("docker-smoke", rc, duration=time.monotonic() - t0, notes=["docker compose up failed"])

    # docker compose --wait blocked until the Web Client compose healthcheck
    # (curl -f http://localhost:3000) reported healthy, so HTTP readiness is
    # already proven by the time we get here. Probe the WebSocket port only;
    # the backend's WS readiness is not part of the compose healthcheck.
    ready = _port_open("127.0.0.1", http_port, timeout=2.0)

    ws_ready = _port_open("127.0.0.1", ws_port, timeout=2.0)

    _run(compose_cmd + ["logs", "--tail=20"], label="docker compose logs", env=compose_env)
    _run(compose_cmd + ["down", "-v"], label="docker compose down -v", env=compose_env)

    if not ready:
        return StageResult(
            "docker-smoke",
            1,
            duration=time.monotonic() - t0,
            notes=[f"HTTP :{http_port} not ready within {_DOCKER_TIMEOUT} s (set IJT_DOCKER_TIMEOUT to override)"],
        )

    notes = [] if ws_ready else [f"WS :{ws_port} not ready — backend may need OPC UA server"]
    return StageResult("docker-smoke", 0, duration=time.monotonic() - t0, notes=notes)


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
def _stage_status(result: StageResult) -> str:
    if result.rc != 0:
        return "failed"
    if result.skipped:
        return "skipped"
    return "passed"


def _summarize_stages(results: list[StageResult]) -> tuple[str, int, dict[str, int]]:
    """Resolve 4-state runner outcome with strict failure precedence.

    Precedence: failed > incomplete > skipped > passed.
    Legitimate optional/cached skips (``StageResult.optional=True``) preserve
    ``passed`` when at least one required stage executed and passed.
    """
    passed_stages = 0
    failed_stages = 0
    skipped_stages = 0
    required_skipped_stages = 0
    optional_skipped_stages = 0
    overall_rc = 0
    for result in results:
        status = _stage_status(result)
        if status == "failed":
            failed_stages += 1
            if overall_rc == 0:
                overall_rc = result.rc if result.rc > 0 else 1
        elif status == "skipped":
            skipped_stages += 1
            if result.optional:
                optional_skipped_stages += 1
            else:
                required_skipped_stages += 1
        else:
            passed_stages += 1

    counts = {
        "total_stages": len(results),
        "passed_stages": passed_stages,
        "failed_stages": failed_stages,
        "skipped_stages": skipped_stages,
        "required_skipped_stages": required_skipped_stages,
        "optional_skipped_stages": optional_skipped_stages,
    }
    if failed_stages > 0:
        return "failed", overall_rc, counts
    if not results:
        return "incomplete", 1, counts
    if passed_stages == 0 and skipped_stages > 0:
        return "skipped", 1, counts
    if required_skipped_stages > 0:
        return "incomplete", 1, counts
    return "passed", 0, counts


def _timing_payload(results: list[StageResult], total_time: float, mode: str) -> dict:
    status, overall_rc, summary = _summarize_stages(results)
    return {
        "schema_version": 1,
        "runner": "web-client",
        "run_token": os.getenv("IJT_CHILD_RUN_TOKEN", ""),
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "status": status,
        "exit_code": overall_rc,
        "total_seconds": round(total_time, 3),
        "results_dir": str(_RESULTS_DIR),
        "summary": summary,
        "stages": [
            {
                "name": result.name,
                "status": _stage_status(result),
                "optional": bool(result.optional),
                "exit_code": result.rc,
                "duration_seconds": round(result.duration, 3),
                "notes": list(result.notes),
            }
            for result in results
        ],
    }


def _write_timing_artifacts(results: list[StageResult], total_time: float, mode: str) -> None:
    payload = _timing_payload(results, total_time, mode)
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    latest_json = json.dumps(payload, indent=2, sort_keys=True)
    latest_line = json.dumps(payload, sort_keys=True, separators=(",", ":"))

    (_RESULTS_DIR / "timing-latest.json").write_text(latest_json + "\n", encoding="utf-8")
    (_RESULTS_DIR / "timing-history.jsonl").write_text(latest_line + "\n", encoding="utf-8")

    child_result_file = os.getenv("IJT_CHILD_RESULT_FILE", "").strip()
    if child_result_file:
        target = Path(child_result_file)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f"{target.name}.tmp")
        tmp_path.write_text(latest_json + "\n", encoding="utf-8")
        os.replace(tmp_path, target)

    _STATE_DIR.mkdir(parents=True, exist_ok=True)
    with _TIMING_HISTORY.open("a", encoding="utf-8") as history:
        history.write(latest_line + "\n")


def _print_summary(results: list[StageResult], total_time: float) -> int:
    _banner("TEST SUMMARY")
    status, overall, summary = _summarize_stages(results)
    for r in results:
        stage_state = _stage_status(r)
        if stage_state == "skipped":
            tag = f"{_C.YELLOW}[SKIP]{_C.RESET}"
        elif stage_state == "passed":
            tag = f"{_C.GREEN}[PASS]{_C.RESET}"
        else:
            tag = f"{_C.RED}[FAIL]{_C.RESET}"
        dur = f"  {r.duration:.1f}s" if r.duration else ""
        print(f"  {tag}  {r.name:<35} exit={r.rc}{dur}")
        for note in r.notes:
            print(f"         {_C.DIM}^ {note}{_C.RESET}")

    print(f"\n  Total time: {total_time:.1f}s")
    if status == "passed":
        print(f"\n{_C.GREEN}{_C.BOLD}  ALL TESTS PASSED{_C.RESET}")
    elif status == "skipped":
        print(f"\n{_C.YELLOW}{_C.BOLD}  ALL STAGES SKIPPED — no tests executed{_C.RESET}")
    elif status == "incomplete":
        req_skip = summary["required_skipped_stages"]
        if summary["total_stages"] == 0:
            print(f"\n{_C.YELLOW}{_C.BOLD}  INCOMPLETE — no stages executed{_C.RESET}")
        else:
            noun = "stage" if req_skip == 1 else "stages"
            print(f"\n{_C.YELLOW}{_C.BOLD}  INCOMPLETE — {req_skip} required {noun} skipped{_C.RESET}")
    else:
        print(f"\n{_C.RED}{_C.BOLD}  SOME TESTS FAILED — review output above{_C.RESET}")
    print("=" * 65 + "\n")
    return overall


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
STAGES = [
    "versions",
    "pip-install",
    "python-lint",
    "python-unit",
    "js-lint",
    "js-unit",
    "private-envelope-performance",
    "private-module-static",
    "infra-lint",
    "python-live",
    "python-opcua",
    "python-backend",
    "python-lifecycle",
    "python-integration",
    "playwright-install",
    "playwright-smoke",
    "playwright-features",
    "playwright-regression",
    "playwright-compatibility-smoke",
    "playwright-e2e",
    "docker-unit",
    "docker-smoke",
]


def _mode_name(args: argparse.Namespace, target_only: bool) -> str:
    if target_only:
        return "target-only"
    if args.phase1_python:
        return "phase1-python"
    if args.phase1_js:
        return "phase1-js"
    if args.phase1:
        return "phase1"
    if args.performance_only:
        return "performance-only"
    if args.phase2:
        return "phase2"
    if args.docker_unit_only:
        return "docker-unit-only"
    if args.docker_smoke_only:
        return "docker-smoke-only"
    if args.docker_only:
        return "docker-only"
    return "full"


@dataclass(frozen=True)
class TargetDependencyRequirements:
    python: bool
    npm: bool


def _target_only_dependency_requirements(args: argparse.Namespace) -> TargetDependencyRequirements:
    """Return dependency families required before a focused live-suite target."""
    return TargetDependencyRequirements(
        python=bool(
            args.python_opcua_only
            or args.python_backend_only
            or args.python_lifecycle_only
            or args.playwright_features_only
            or args.playwright_regression_only
            or args.compatibility_smoke_only
        ),
        npm=bool(
            args.playwright_smoke_only
            or args.playwright_features_only
            or args.playwright_regression_only
            or args.compatibility_smoke_only
        ),
    )


def _run_target_dependency_stages(
    args: argparse.Namespace,
    python: Path,
    results: list[StageResult],
) -> bool:
    """Run prerequisite install/verification stages for focused live-suite targets."""
    requirements = _target_only_dependency_requirements(args)
    if requirements.python:
        result = _stage_pip_install(python, required_modules=_PYTHON_TARGET_REQUIRED_MODULES)
        results.append(result)
        if result.rc != 0:
            return False
    if requirements.npm:
        result = _stage_npm_install(
            required=True,
            required_packages=_PLAYWRIGHT_REQUIRED_PACKAGES,
            required_bins=_PLAYWRIGHT_REQUIRED_BINS,
        )
        results.append(result)
        if result.rc != 0:
            return False
    return True


def main() -> int:
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    _cleanup_caches(ROOT)  # pre-run: clear stale caches from interrupted runs
    _prepare_tmp_dir()

    parser = argparse.ArgumentParser(
        description="IJT Web Client cross-platform test runner",
        epilog=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--all", action="store_true", help="Run every stage (unit + live + E2E)")
    parser.add_argument("--integration", action="store_true", help="Include live OPC UA + WS backend tests")
    parser.add_argument("--e2e", action="store_true", help="Include Playwright smoke + E2E tests")
    # CI-compatible phase flags (mirrors other project runners)
    parser.add_argument("--phase1", action="store_true", help="Static/unit tests only — no live/E2E stages (CI use)")
    parser.add_argument(
        "--phase1-python",
        action="store_true",
        help="Python Phase 1 lane only — versions, pip install, Python lint/unit tests, and infra lint",
    )
    parser.add_argument(
        "--phase1-js",
        action="store_true",
        help="JavaScript Phase 1 lane only — versions, npm install, JS lint, and JS unit tests",
    )
    parser.add_argument("--phase2", action="store_true", help="Live/E2E stages only — skip static analysis (CI use)")
    parser.add_argument(
        "--performance-only",
        action="store_true",
        help="Run only isolated JavaScript performance budgets",
    )
    parser.add_argument(
        "--skip-performance",
        action="store_true",
        help="Defer JavaScript performance budgets to an external isolated runner",
    )
    parser.add_argument(
        "--docker-only",
        action="store_true",
        help="Docker in-image unit + production smoke only — skip static/live/E2E (System Tests parity)",
    )
    parser.add_argument(
        "--docker-unit-only",
        action="store_true",
        help="Build --target test and run Python+JS unit inside the image only",
    )
    parser.add_argument(
        "--docker-smoke-only",
        action="store_true",
        help="Production image compose smoke only (no in-image unit)",
    )
    parser.add_argument(
        "--skip-docker",
        action="store_true",
        help="Skip Docker unit/smoke even when Docker is available",
    )
    parser.add_argument("--python-opcua-only", action="store_true", help="Run only direct OPC UA Python live tests")
    parser.add_argument("--python-backend-only", action="store_true", help="Run only Python WebSocket backend tests")
    parser.add_argument(
        "--python-lifecycle-only", action="store_true", help="Run only Python WebSocket lifecycle tests"
    )
    parser.add_argument("--playwright-smoke-only", action="store_true", help="Run only Playwright smoke tests")
    parser.add_argument("--playwright-features-only", action="store_true", help="Run only Playwright feature E2E tests")
    parser.add_argument(
        "--playwright-regression-only", action="store_true", help="Run only Playwright regression E2E tests"
    )
    parser.add_argument(
        "--compatibility-smoke-only", action="store_true", help="Run only Web Client Compatibility Smoke"
    )
    parser.add_argument("--list", action="store_true", help="Print available stages and exit")
    parser.add_argument(
        "--private-modules",
        choices=_OPTIONAL_PRIVATE_MODULE_CHOICES,
        default=os.getenv("IJT_PRIVATE_MODULES", "auto"),
        help=(
            "Optional private-module policy: auto=default "
            "(run when submodule is present, silently skip when absent), "
            "skip=never run optional checks, require=fail if unavailable"
        ),
    )
    parser.add_argument(
        "--opcua-endpoint", default=os.getenv("OPCUA_TEST_ENDPOINT", f"opc.tcp://localhost:{_opcua_server_port()}")
    )
    parser.add_argument("--ws-url", default=os.getenv("WS_TEST_URL", "ws://localhost:8001"))
    parser.add_argument("--ui-url", default=os.getenv("UI_TEST_BASE_URL", "http://127.0.0.1:3000"))
    args = parser.parse_args()
    private_modules_mode = args.private_modules.strip().lower()
    if private_modules_mode not in _OPTIONAL_PRIVATE_MODULE_CHOICES:
        parser.error("invalid --private-modules mode: choose one of skip, auto, require")
    args.private_modules = private_modules_mode
    # Keep policy consistent across all subprocess stages (pytest, npm, etc.).
    os.environ["IJT_PRIVATE_MODULES"] = private_modules_mode

    targeted_flags = [
        args.python_opcua_only,
        args.python_backend_only,
        args.python_lifecycle_only,
        args.playwright_smoke_only,
        args.playwright_features_only,
        args.playwright_regression_only,
        args.compatibility_smoke_only,
    ]
    if sum(1 for flag in targeted_flags if flag) > 1:
        parser.error("choose only one targeted live-suite flag")
    docker_mode_flags = [args.docker_only, args.docker_unit_only, args.docker_smoke_only]
    if sum(1 for flag in docker_mode_flags if flag) > 1:
        parser.error("choose only one of --docker-only / --docker-unit-only / --docker-smoke-only")

    if args.performance_only:
        conflicts = [
            flag
            for enabled, flag in (
                (args.all, "--all"),
                (args.integration, "--integration"),
                (args.e2e, "--e2e"),
                (args.phase1, "--phase1"),
                (args.phase1_python, "--phase1-python"),
                (args.phase1_js, "--phase1-js"),
                (args.phase2, "--phase2"),
                (args.docker_only, "--docker-only"),
                (args.docker_unit_only, "--docker-unit-only"),
                (args.docker_smoke_only, "--docker-smoke-only"),
                (args.skip_performance, "--skip-performance"),
            )
            if enabled
        ]
        if any(targeted_flags):
            conflicts.append("targeted live-suite flags")
        if conflicts:
            parser.error(f"--performance-only cannot be combined with {', '.join(conflicts)}")

    phase1_lane_flags = [args.phase1_python, args.phase1_js]
    if any(phase1_lane_flags):
        conflicts = []
        if args.all:
            conflicts.append("--all")
        if args.integration:
            conflicts.append("--integration")
        if args.e2e:
            conflicts.append("--e2e")
        if args.phase1:
            conflicts.append("--phase1")
        if args.phase2:
            conflicts.append("--phase2")
        if args.docker_only:
            conflicts.append("--docker-only")
        if args.docker_unit_only:
            conflicts.append("--docker-unit-only")
        if args.docker_smoke_only:
            conflicts.append("--docker-smoke-only")
        if sum(1 for flag in phase1_lane_flags if flag) > 1:
            conflicts.append("--phase1-python/--phase1-js")
        if any(targeted_flags):
            conflicts.append("targeted live-suite flags")
        if conflicts:
            parser.error(f"--phase1-python/--phase1-js cannot be combined with {', '.join(conflicts)}")

    # Bootstrap: local runs always use an IJT-owned venv. GitHub Actions and
    # Docker are already isolated and may use their provided Python directly.
    if not _ENV_IS_PRE_ISOLATED and not _inside_venv():
        _relaunch_under_venv()
        return 0  # unreachable after sys.exit(); satisfies type checker

    if args.compatibility_smoke_only:
        _apply_compatibility_smoke_defaults(args)

    if args.list:
        print("Available stages:")
        for s in STAGES:
            print(f"  {s}")
        return 0

    run_live = args.integration or args.all or args.phase2
    run_e2e = args.e2e or args.all or args.phase2
    target_only = any(targeted_flags)
    mode = _mode_name(args, target_only)
    skip_static = args.phase2 or args.docker_only or args.docker_unit_only or args.docker_smoke_only or target_only
    phase1_only = args.phase1 or args.phase1_python or args.phase1_js

    python = Path(sys.executable)
    t_start = time.monotonic()

    # Check availability upfront — drives auto-detection of optional stages
    opcua_host, opcua_port = _parse_opcua_host_port(args.opcua_endpoint)
    ws_host, ws_port = _parse_ws_host_port(args.ws_url)
    opcua_up = _port_open(opcua_host, opcua_port)
    ws_up = _port_open(ws_host, ws_port)
    docker_explicit = args.docker_only or args.docker_unit_only or args.docker_smoke_only
    docker_up = False if (target_only or phase1_only or docker_explicit or args.skip_docker) else _docker_available()

    # Auto-detect optional stages when not explicitly requested
    # --phase1: force off all live/docker stages
    run_docker_unit = False
    run_docker_smoke = False
    if phase1_only:
        run_live = False
        run_e2e = False
    elif args.docker_unit_only:
        run_live = False
        run_e2e = False
        run_docker_unit = not args.skip_docker
    elif args.docker_smoke_only:
        run_live = False
        run_e2e = False
        run_docker_smoke = not args.skip_docker
    elif args.docker_only:
        run_live = False
        run_e2e = False
        run_docker_unit = not args.skip_docker
        run_docker_smoke = not args.skip_docker
    else:
        run_live = run_live or opcua_up
        run_e2e = run_e2e or ws_up
        run_docker = (args.all or docker_up) and not args.skip_docker
        run_docker_unit = run_docker
        run_docker_smoke = run_docker

    _banner("IJT Web Client — Cross-Platform Test Runner")
    _info(f"Python  : {python}")
    _info(f"Root    : {ROOT}")
    _info(f"OS      : {sys.platform} / {platform.machine()}")
    _info(f"OPC UA  : {'UP' if opcua_up else 'not reachable'} ({args.opcua_endpoint})")
    _info(f"WS      : {'UP' if ws_up else 'not reachable'} ({args.ws_url})")
    docker_label = (
        "disabled (--skip-docker)"
        if args.skip_docker
        else (
            "deferred (checked under lock)"
            if docker_explicit
            else ("not needed" if (target_only or phase1_only) else ("available" if docker_up else "not available"))
        )
    )
    _info(f"Docker  : {docker_label}")

    if (args.integration or args.all) and not opcua_up:
        _warn(f"OPC UA server NOT reachable at {args.opcua_endpoint} — live tests will be skipped")
    if (args.e2e or args.all) and not ws_up:
        _warn(f"WebSocket backend NOT reachable at {args.ws_url} — runner will try to auto-start it for E2E")

    results: list[StageResult] = []

    # Wipe previous run's results so the local copy always reflects the latest run only
    shutil.rmtree(_RESULTS_DIR, ignore_errors=True)
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    if args.performance_only:
        results.append(_stage_versions())
        npm_install = _stage_npm_install(required=True)
        results.append(npm_install)
        if npm_install.rc == 0:
            results.append(_stage_js_performance(args.private_modules, required=True))
        total_time = time.monotonic() - t_start
        _write_timing_artifacts(results, total_time, mode)
        rc = _print_summary(results, total_time)
        _cleanup_caches(ROOT)
        return rc

    if target_only:
        if not _run_target_dependency_stages(args, python, results):
            total_time = time.monotonic() - t_start
            _write_timing_artifacts(results, total_time, mode)
            rc = _print_summary(results, total_time)
            _cleanup_caches(ROOT)
            return rc

        if args.python_opcua_only:
            results.append(
                _run_with_owned_services(
                    python=python,
                    name="python-opcua",
                    need_ws=False,
                    ws_url=args.ws_url,
                    stage=lambda: _stage_python_opcua(python),
                )
            )
        elif args.python_backend_only:
            results.append(
                _run_with_owned_services(
                    python=python,
                    name="python-backend",
                    need_ws=True,
                    ws_url=args.ws_url,
                    stage=lambda: _stage_python_backend(python),
                )
            )
        elif args.python_lifecycle_only:
            results.append(
                _run_with_owned_services(
                    python=python,
                    name="python-lifecycle",
                    need_ws=True,
                    ws_url=args.ws_url,
                    stage=lambda: _stage_python_lifecycle(python),
                )
            )
        elif args.playwright_smoke_only:
            pw_install = _stage_playwright_install()
            results.append(pw_install)
            if not pw_install.skipped and pw_install.rc == 0:
                results.append(_stage_playwright_smoke())
        elif args.playwright_features_only:
            pw_install = _stage_playwright_install()
            results.append(pw_install)
            if not pw_install.skipped and pw_install.rc == 0:
                results.append(
                    _run_playwright_features_with_owned_pool(
                        python=python,
                        name="playwright-features",
                        ws_url=args.ws_url,
                        ui_url=args.ui_url,
                        workers=_PLAYWRIGHT_FEATURE_WORKERS,
                    )
                )
        elif args.playwright_regression_only:
            pw_install = _stage_playwright_install()
            results.append(pw_install)
            if not pw_install.skipped and pw_install.rc == 0:
                results.append(
                    _run_with_owned_services(
                        python=python,
                        name="playwright-regression",
                        need_ws=True,
                        ws_url=args.ws_url,
                        stage=lambda: _stage_playwright_regression(args.ws_url, args.ui_url),
                    )
                )
        elif args.compatibility_smoke_only:
            ffmpeg_install = _stage_playwright_ffmpeg_install()
            results.append(ffmpeg_install)
            if ffmpeg_install.rc == 0:
                results.append(
                    _run_with_owned_services(
                        python=python,
                        name="playwright-compatibility-smoke",
                        need_ws=True,
                        ws_url=args.ws_url,
                        stage=lambda: _stage_playwright_compatibility_smoke(args.ws_url, args.ui_url),
                    )
                )

        total_time = time.monotonic() - t_start
        _write_timing_artifacts(results, total_time, mode)
        rc = _print_summary(results, total_time)
        _cleanup_caches(ROOT)
        return rc

    # ── Static / unit stages (skipped when --phase2) ──────────────────────────
    if not skip_static:
        results.append(_stage_versions())
        if args.phase1_js:
            # The private-module lane runs the Envelope module's own pytest
            # suite via `python -m pytest` (see _stage_optional_private_module_static),
            # so pytest (and friends from requirements-dev.txt) must be
            # installed in this venv even though the rest of this lane is
            # otherwise JS-only. Only install when that pytest invocation will
            # actually happen — i.e. private modules aren't disabled and the
            # Envelope submodule's own python/tests directory is checked out —
            # so the common public-contributor lane (no private submodule)
            # doesn't pay for an unused pip install.
            if (
                args.private_modules.strip().lower() != "skip"
                and (_OPTIONAL_PRIVATE_ENVELOPE_DIR / "python" / "tests").is_dir()
            ):
                results.append(_stage_pip_install(python, required_modules=("pytest",)))
            results.append(_stage_npm_install())
            results.append(_stage_js_lint())
            results.append(_stage_js_unit())
            results.append(_stage_optional_private_module_static(args.private_modules, python))
            if not args.skip_performance:
                results.append(_stage_js_performance(args.private_modules))
        elif args.phase1_python:
            results.append(_stage_pip_install(python))
            results.append(_stage_python_lint(python))
            results.append(_stage_python_unit(python))
            results.append(_stage_infra_lint())
        else:
            results.append(_stage_pip_install(python))
            results.append(_stage_npm_install())
            results.extend(
                _run_combined_phase1(
                    python,
                    args.private_modules,
                    include_performance=not args.skip_performance,
                )
            )

    # ── Live + Integration tests (Phase 2 — skipped when --phase1) ────────────
    # Auto-launch server ONCE and share it between live and integration stages.
    # This ensures live tests are not skipped just because the server was not
    # running at startup — the same auto-launch logic that integration uses.
    _srv_started = False
    _srv_port_open = False
    _srv_proc: subprocess.Popen | None = None
    try:
        docker_modes_only = args.docker_only or args.docker_unit_only or args.docker_smoke_only
        if not phase1_only and not docker_modes_only:
            _srv_started, _srv_port_open, _srv_proc = _maybe_start_opcua_server()
            if run_live:
                if _srv_port_open:
                    results.append(_with_simulator_launch_notes(_stage_python_live(python)))
                else:
                    _skip("python-live: OPC UA server not available")
                    results.append(
                        _with_simulator_launch_notes(
                            StageResult("python-live", 0, skipped=True, notes=["OPC UA server not available"])
                        )
                    )

            if run_live or docker_up or _srv_port_open:
                # Pass prestarted so integration stage re-uses the running server.
                # Keep this same server alive through Playwright E2E below.
                results.append(
                    _with_simulator_launch_notes(
                        _stage_python_integration(python, prestarted=(_srv_started, _srv_port_open, _srv_proc))
                    )
                )
            else:
                _skip("python-integration: OPC UA server not available and Docker not running")
                results.append(
                    StageResult(
                        "python-integration",
                        0,
                        skipped=True,
                        optional=not (args.all or args.integration or args.phase2),
                        notes=["start OPC UA server or Docker to enable"],
                    )
                )

        # Hint: multi-version testing via pyenv
        if _cmd_available("pyenv"):
            _info("pyenv detected — multi-version testing available: pyenv local X.Y.Z && python run_all_tests.py")

        # ── Playwright (smoke always runs; E2E auto-detected or explicit) ─────────
        if not phase1_only and not docker_modes_only:
            pw_install = _stage_playwright_install()
            results.append(pw_install)

            if not pw_install.skipped and pw_install.rc == 0:
                # Smoke always runs — catches 404s, JS errors, missing assets
                results.append(_stage_playwright_smoke())

                if run_e2e:
                    ws_ready = _port_open(ws_host, ws_port, timeout=1.0)
                    ws_started = False
                    ws_proc: subprocess.Popen | None = None
                    if not ws_ready:
                        ws_started, ws_ready, ws_proc = _maybe_start_websocket_backend(
                            python,
                            ws_host,
                            ws_port,
                            runtime_resources_dir=_RESULTS_DIR / f"runtime-resources-{ws_port}",
                        )
                    try:
                        if not _srv_port_open:
                            _skip("playwright-e2e: OPC UA server not available")
                            results.append(
                                _with_simulator_launch_notes(
                                    StageResult(
                                        "playwright-e2e", 0, skipped=True, notes=["OPC UA server not available"]
                                    )
                                )
                            )
                        elif ws_ready:
                            results.append(_stage_playwright_e2e(args.ws_url, args.ui_url))
                        else:
                            _skip("playwright-e2e: WebSocket backend not reachable")
                            results.append(
                                StageResult(
                                    "playwright-e2e", 0, skipped=True, notes=["WebSocket backend not reachable"]
                                )
                            )
                    finally:
                        if ws_started:
                            _stop_websocket_backend(ws_proc)
    finally:
        if _srv_started:
            _stop_opcua_server(_srv_proc)

    # ── Docker unit + smoke (unit mirrors System Tests webclient-docker) ─────
    docker_skip_optional = (bool(args.skip_docker) and not docker_explicit) or not (
        args.all or docker_explicit or args.phase2
    )
    if not phase1_only and run_docker_unit:
        results.append(_stage_docker_unit())
    elif not phase1_only and not args.docker_smoke_only:
        reason = "disabled via --skip-docker" if args.skip_docker else _docker_skip_reason()
        _skip(f"docker-unit: {reason}")
        results.append(StageResult("docker-unit", 0, skipped=True, optional=docker_skip_optional, notes=[reason]))

    if not phase1_only and run_docker_smoke:
        results.append(_stage_docker_smoke())
    elif not phase1_only and not args.docker_unit_only:
        reason = "disabled via --skip-docker" if args.skip_docker else _docker_skip_reason()
        _skip(f"docker-smoke: {reason}")
        results.append(StageResult("docker-smoke", 0, skipped=True, optional=docker_skip_optional, notes=[reason]))

    total_time = time.monotonic() - t_start
    _write_timing_artifacts(results, total_time, mode)
    rc = _print_summary(results, total_time)
    _cleanup_caches(ROOT)
    return rc


def _force_rmtree(path: Path) -> None:
    """Remove a directory tree, handling Windows read-only / locked files."""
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
    raise SystemExit(main())
