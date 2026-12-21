#!/usr/bin/env python3
"""
run_all_tests.py -- Top-level test runner for the
UA-for-Industrial-Joining-Technologies repository.

Architecture: Two-phase execution
  Phase 1a (PARALLEL)  -- static analysis + unit tests, no OPC UA server required.
                          Delegates to each sub-project's own run_all_tests.py --phase1,
                          ensuring local runs cover CI checks or stricter (e.g. testclient
                          runs full phase1 locally, matching ci.yml pytest tests/unit/ run):
                            - ruff, mypy, bandit (Python projects)
                            - ESLint, npm audit (Node/JS projects)
                            - dotnet format, NuGet vulnerability scan (C# project)
                            - hadolint, yamllint (Server / Docker)
                          Extra root-level checks: repo-static-gitignore-check,
                          repo-static-markdown-leak-check, repo-static-root-tests,
                          GHA workflow validation.
  Phase 1b (SERIAL)     -- timing-sensitive Web Client performance budgets.
                          Runs only after all parallel Phase 1a workers exit.
  Phase 2 (PARALLEL)   -- live integration tests, no shared server.
                          Each sub-runner owns its server on a dedicated port
                          and manages its full lifecycle independently:
                            - Server smoke    -> native/default server port (40451)
                            - Console Client  → OPCUA_SERVER_PORT_CONSOLE_CLIENT (40461)
                            - Test Client     → OPCUA_SERVER_PORT_TEST_CLIENT    (40462)
                            - Web Client      → dedicated per-suite ports        (40463+)
                            - C# Client       → OPCUA_SERVER_PORT_CSHARP_CLIENT  (40464)
                            - Linux package   → Docker smoke port (40465)
                            - OPC UA Security → opt-in C#/Console Windows/Linux targets (40475+)
                          Release 2 clients do not share 40451.

Usage:
  python run_all_tests.py                    # full run (Phase 1a + Phase 1b + Phase 2)
  python run_all_tests.py --phase1           # static + unit tests only (no server)
  python run_all_tests.py --phase2           # server smoke + live tests
  python run_all_tests.py --private-modules require
      # force internal private-module checks in delegated Web Client suite(s)
  python run_all_tests.py --internal-private-modules
      # convenience alias for --private-modules require
  python run_all_tests.py --phase2 --opcua-security
      # Phase 2 plus C#/Console OPC UA security targets
  python run_all_tests.py --suite repo-static-markdown-leak-check # single suite by name
  python run_all_tests.py --suite server-smoke  # focused server smoke on port 40451
  python run_all_tests.py --suite server-linux-package-smoke  # Docker smoke on port 40465
  python run_all_tests.py --suite csharp-client-opcua-security-windows
      # one focused OPC UA security target
  python run_all_tests.py --suite web-client-compatibility-smoke
      # Windows + Edge opt-in compatibility smoke
  python run_all_tests.py --ci-mode         # force child runners through CI codepaths
  python run_all_tests.py --verbose          # DEBUG-level logging
  python run_all_tests.py --help

Environment variables:
  IJT_PRIVATE_MODULES  skip|auto|require policy forwarded to delegated
                       sub-runners (default: auto — run optional checks when
                       the submodule is present, silently skip when absent)
  IJT_SUITE_TIMEOUT     Per-suite timeout in seconds (default: 600, Test Client static: 900)
  IJT_DOCKER_BUILD_TIMEOUT
                        Docker image build timeout in seconds (default: 1200)
  IJT_WEB_E2E_FEATURES_TIMEOUT
                        Override timeout for the web-client-e2e-features suite
                        (default: 1200). This is an outer guard; the Web
                        Client runner owns the inner Playwright timeout so it
                        can still write traces/JUnit before the root runner
                        kills a stuck child process.
  IJT_WEB_E2E_REGRESSION_TIMEOUT
                        Override timeout for the web-client-e2e-regression
                        suite (default: 1800). This suite owns its budget
                        independently because it bundles OPC UA server boot,
                        WebSocket bridge, UI dev server, and a full Playwright
                        regression project run.
  IJT_VITEST_MAX_WORKERS
                        Cap vitest workers for Web/Node JS unit suites under
                        parallel Phase 1a (default: max(1, min(8, cpu_count//4))).
                        Prevents one-worker-per-file storms on loaded hosts.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

# Suppress __pycache__ / .pyc generation and force unbuffered child stdout
# so delegated runner banners stay ordered with subprocess output.
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
os.environ.setdefault("PYTHONUNBUFFERED", "1")
sys.dont_write_bytecode = True

if str(Path(__file__).parent / "scripts") not in sys.path:
    sys.path.insert(0, str(Path(__file__).parent / "scripts"))

from runner_ownership import resource_lock
from tool_bootstrap import (
    ensure_requirements_environment,
    ensure_uv,
    environment_python,
    import_simulator_extract,
    preparation_lock,
)
from verify_junit_report import parse_and_validate_junit_xml, verify_junit_report

from reporting.timing_artifacts import local_runner_timing_payload, write_timing_bundle

# ---------------------------------------------------------------------------
# Colour / ANSI helpers
# ---------------------------------------------------------------------------


def _enable_ansi_windows() -> bool:
    """Enable virtual-terminal processing on Windows 10+ consoles."""
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
            return True
        return False
    except Exception:
        return False


_USE_COLOUR: bool = False  # resolved in main() after arg parsing


def _c(ansi: str, text: str) -> str:
    return f"{ansi}{text}\033[0m" if _USE_COLOUR else text


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _strip_ansi(text: str) -> str:
    """Remove terminal colour/control sequences before parsing tool summaries."""
    return _ANSI_RE.sub("", text)


# ---------------------------------------------------------------------------
# Logging setup -- single stream to stdout, optional colour
# ---------------------------------------------------------------------------


class _ColourFormatter(logging.Formatter):
    _CODES = {
        logging.DEBUG: "\033[2m",
        logging.INFO: "",
        logging.WARNING: "\033[93m",
        logging.ERROR: "\033[91m",
        logging.CRITICAL: "\033[91m\033[1m",
    }
    _RESET = "\033[0m"

    def __init__(self, use_colour: bool) -> None:
        super().__init__(
            fmt="%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%H:%M:%S",
        )
        self._use_colour = use_colour

    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        if self._use_colour:
            code = self._CODES.get(record.levelno, "")
            if code:
                return f"{code}{msg}{self._RESET}"
        return msg


def _setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    use_colour = sys.stdout.isatty() and (os.name != "nt" or _enable_ansi_windows())
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_ColourFormatter(use_colour))
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(handler)


log = logging.getLogger("run_all_tests")

# ---------------------------------------------------------------------------
# Banner / result helpers
# ---------------------------------------------------------------------------


def _banner(title: str) -> None:
    width = 64
    bar = "\u2550" * width
    pad = title.ljust(width - 2)
    lines = [
        "",
        _c("\033[96m\033[1m", f"\u2554{bar}\u2557"),
        _c("\033[96m\033[1m", f"\u2551  {pad}\u2551"),
        _c("\033[96m\033[1m", f"\u255a{bar}\u255d"),
    ]
    sys.stdout.write("\n".join(lines) + "\n")
    sys.stdout.flush()


def _result_line(
    ok: bool,
    skipped: bool,
    name: str,
    duration: float,
    note: str = "",
    *,
    incomplete: bool = False,
) -> None:
    if not ok and not skipped:
        icon, colour, status = "\u2718", "\033[91m", " FAILED"
    elif incomplete:
        icon, colour, status = "\u25b2", "\033[93m", " INCOMPLETE"
    elif skipped:
        icon, colour, status = "\u25cb", "\033[93m", " (skipped)"
    else:
        icon, colour, status = "\u2714", "\033[92m", ""
    suffix = f"  {note}" if note else ""
    line = f"  {icon} {name}{status} ({duration:.1f}s){suffix}"
    sys.stdout.write(_c(colour, line) + "\n")
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# Key paths
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent
ROOT = REPO_ROOT  # alias used by GHA validation helpers
PYTHON_CONSTRAINTS = REPO_ROOT / "constraints.txt"
SERVER_DIR = REPO_ROOT / "OPC_UA_Servers" / "Release2"
_NATIVE_BINARY_WIN = SERVER_DIR / "OPC_UA_IJT_Server_Simulator" / "opcua_ijt_demo_application.exe"
_NATIVE_BINARY_LINUX = (
    SERVER_DIR / "OPC_UA_IJT_Server_Simulator_Linux" / "opcua_ijt_demo_application"
)
_LINUX_PACKAGE_ZIP = SERVER_DIR / "OPC_UA_IJT_Server_Simulator_Linux.zip"
CSHARP_DIR = REPO_ROOT / "OPC_UA_Clients" / "Release2" / "IJT_CSharp_Client"
CONSOLE_DIR = REPO_ROOT / "OPC_UA_Clients" / "Release2" / "IJT_Console_Client"
PERFORMANCE_DIR = REPO_ROOT / "OPC_UA_Clients" / "Release2" / "IJT_Performance_Client"
TEST_CLIENT_DIR = REPO_ROOT / "OPC_UA_Clients" / "Release2" / "IJT_Test_Client"
WEB_CLIENT_DIR = REPO_ROOT / "OPC_UA_Clients" / "Release2" / "IJT_Web_Client"
_PRIVATE_ENVELOPE_DIR = WEB_CLIENT_DIR / "src" / "javascripts" / "views" / "envelope"
_PRIVATE_ENVELOPE_PERFORMANCE_TEST = (
    _PRIVATE_ENVELOPE_DIR / "tests" / "unit" / "automatic-stepwise-performance.test.mjs"
)
NODE_CLIENT_DIR = REPO_ROOT / "OPC_UA_Clients" / "Release1" / "IJT_Node_Client"
SMOKE_TEST = SERVER_DIR / "tests" / "smoke_test.py"
_RUNNER_SCRIPT_PATHS: tuple[Path, ...] = (
    NODE_CLIENT_DIR / "run_all_tests.py",
    CSHARP_DIR / "run_all_tests.py",
    CONSOLE_DIR / "run_all_tests.py",
    PERFORMANCE_DIR / "run_all_tests.py",
    TEST_CLIENT_DIR / "run_all_tests.py",
    WEB_CLIENT_DIR / "run_all_tests.py",
    SERVER_DIR / "run_all_tests.py",
)
_PRIVATE_MODULE_POLICY_CHOICES: tuple[str, ...] = ("skip", "auto", "require")
_OPTIONAL_IMPORT_GUARD_PATHS: tuple[Path, ...] = _RUNNER_SCRIPT_PATHS + (
    TEST_CLIENT_DIR / "scripts" / "make_specification_test_summary.py",
    TEST_CLIENT_DIR / "scripts" / "reporting" / "specification_test_summary.py",
    TEST_CLIENT_DIR / "scripts" / "make_excel_report.py",
)

# ---------------------------------------------------------------------------
# Canonical OPC UA server port assignments — change here, change everywhere.
# Each value is the port the OPC UA server instance listens on for that client.
# ---------------------------------------------------------------------------
OPCUA_SERVER_PORT_CONSOLE_CLIENT = 40461  # server port the Console Client connects to
OPCUA_SERVER_PORT_TEST_CLIENT = 40462  # server port the Test Client connects to
OPCUA_SERVER_PORT_WEB_CLIENT = 40463  # first Web Client live-suite server port
OPCUA_SERVER_PORT_CSHARP_CLIENT = 40464  # server port the C# Client connects to
OPCUA_SERVER_PORT_SERVER_DOCKER = 40465  # Docker/Linux package smoke test
OPCUA_SERVER_PORT_WEB_CLIENT_BACKEND = 40466
OPCUA_SERVER_PORT_WEB_CLIENT_LIFECYCLE = 40467
OPCUA_SERVER_PORT_WEB_CLIENT_E2E_SMOKE = 40468
OPCUA_SERVER_PORT_WEB_CLIENT_E2E_FEATURES = 40469
OPCUA_SERVER_PORT_CSHARP_OPCUA_SECURITY_WINDOWS = 40475
OPCUA_SERVER_PORT_CSHARP_OPCUA_SECURITY_LINUX = 40476
OPCUA_SERVER_PORT_CONSOLE_OPCUA_SECURITY_WINDOWS = 40477
OPCUA_SERVER_PORT_CONSOLE_OPCUA_SECURITY_LINUX = 40478
OPCUA_SERVER_PORT_WEB_CLIENT_E2E_REGRESSION = 40480
OPCUA_SERVER_PORT_PERFORMANCE_CLIENT = 40485  # server port the Performance Client connects to
WEB_CLIENT_WS_PORT_BACKEND = 8002
WEB_CLIENT_WS_PORT_LIFECYCLE = 8003
WEB_CLIENT_WS_PORT_E2E_SMOKE = 8004
WEB_CLIENT_WS_PORT_E2E_FEATURES = 8005
WEB_CLIENT_WS_PORT_E2E_REGRESSION = 8010
WEB_CLIENT_WS_PORT_DOCKER_SMOKE = 8011
WEB_CLIENT_UI_PORT_E2E_SMOKE = 3004
WEB_CLIENT_UI_PORT_E2E_FEATURES = 3005
WEB_CLIENT_UI_PORT_E2E_REGRESSION = 3006
WEB_CLIENT_UI_PORT_DOCKER_SMOKE = 3008


def _int_env(name: str, default: int) -> int:
    """Read an integer env var, treating unset/empty/whitespace as default.

    ``os.getenv(name, default)`` returns an empty string when the variable is
    set-but-empty (a common case in CI matrices that pass blank values for
    optional inputs). Plain ``int(os.getenv(...))`` raises ValueError on those
    blanks; this helper falls back to the default instead. Non-empty invalid
    values fail loudly because they indicate a misconfigured caller.
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


WEB_CLIENT_E2E_FEATURE_WORKERS = _int_env(
    "IJT_PLAYWRIGHT_FEATURE_WORKERS",
    1 if os.getenv("CI") else 4,
)
WEB_CLIENT_RESULTS_DIR = WEB_CLIENT_DIR / "test-results"


def _default_vitest_max_workers() -> int:
    """Nested Phase 1a budget: leave headroom for sibling static suites."""
    cpus = os.cpu_count() or 4
    return max(1, min(8, cpus // 4))


def _vitest_nested_env() -> dict[str, str]:
    """Env forwarded to Web/Node runners so vitest.config.mjs caps workers."""
    return {
        "IJT_VITEST_MAX_WORKERS": str(
            _int_env("IJT_VITEST_MAX_WORKERS", _default_vitest_max_workers())
        )
    }


# Release 1 / Node client — legacy default, unchanged for backward compatibility.
# Smoke / utility suites also use this port: they specifically test the server's
# native/default configuration, so 40451 is intentional and correct there.
# Release 2 sub-runners each own their dedicated port above.
OPCUA_PORT = 40451

IS_WINDOWS = sys.platform == "win32"
IS_CI = bool(os.getenv("CI"))

SUITE_TIMEOUT = _int_env("IJT_SUITE_TIMEOUT", 600)  # 10 min default
DOCKER_BUILD_TIMEOUT = _int_env("IJT_DOCKER_BUILD_TIMEOUT", 1200)
ROOT_VENV_SYNC_TIMEOUT = _int_env("IJT_ROOT_VENV_SYNC_TIMEOUT", 600)
ZIZMOR_TIMEOUT = _int_env("IJT_ZIZMOR_TIMEOUT", 300)
WEB_CLIENT_E2E_FEATURES_TIMEOUT = _int_env("IJT_WEB_E2E_FEATURES_TIMEOUT", 1200)
# Web Client Playwright regression suite owns its budget independently of the
# generic SUITE_TIMEOUT: it boots an OPC UA server, a WebSocket bridge, the UI
# dev server, then runs the full `--project=regression` Playwright journey
# (currently >600s in CI). Bumped to 30 min with env override so future growth
# in regression coverage does not silently exceed the default 600s budget.
WEB_CLIENT_E2E_REGRESSION_TIMEOUT = _int_env("IJT_WEB_E2E_REGRESSION_TIMEOUT", 1800)
_RUNNER_ENV_DIR = REPO_ROOT / "tmp" / "runner-env"
# Shared with Web Client docker-smoke so parallel Phase 2 Docker suites do not
# race Docker Desktop's contexts/meta/*.json on Windows.
_DOCKER_CLI_LOCK = REPO_ROOT / "tmp" / "docker-cli.lock"
_DOCKER_CLI_LOCK_TIMEOUT = DOCKER_BUILD_TIMEOUT + 300
_SERVER_SMOKE_REQUIREMENTS_LOCK = threading.Lock()
_server_smoke_requirements_ready = False


def _pip_constraint_args() -> list[str]:
    return ["-c", str(PYTHON_CONSTRAINTS)] if PYTHON_CONSTRAINTS.exists() else []


@contextlib.contextmanager
def _docker_cli_exclusive():
    """Serialize Docker CLI across parallel root-runner suites."""
    with preparation_lock(_DOCKER_CLI_LOCK, timeout=_DOCKER_CLI_LOCK_TIMEOUT):
        yield


# ---------------------------------------------------------------------------
# Suite result
# ---------------------------------------------------------------------------


class SuiteStatus(StrEnum):
    """Canonical 4-state suite outcome: FAILED > INCOMPLETE > SKIPPED > PASSED."""

    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    INCOMPLETE = "incomplete"


@dataclass
class SuiteResult:
    name: str
    ok: bool
    duration: float = 0.0
    skipped: bool = False
    incomplete: bool = False
    required: bool = True
    output: str = ""  # captured stdout+stderr; printed atomically after run
    notes: list[str] = field(default_factory=list)
    counts: str = ""  # parsed test counts, e.g. "490 passed, 3 skipped"

    @property
    def status(self) -> SuiteStatus:
        """Resolve suite state with strict failure precedence."""
        if not self.ok and not self.skipped:
            return SuiteStatus.FAILED
        if self.incomplete:
            return SuiteStatus.INCOMPLETE
        if self.skipped:
            return SuiteStatus.SKIPPED
        return SuiteStatus.PASSED


@dataclass
class StepResult:
    """Lightweight result for root-level pre-flight checks (GHA validation, etc.)."""

    name: str
    status: str  # PASS | FAIL | SKIP | WARN
    detail: str = ""


# ---------------------------------------------------------------------------
# Tool availability
# ---------------------------------------------------------------------------


def _check_tool(cmd: list[str], name: str) -> bool:
    """Return True if the tool runs successfully; warn (not error) if missing."""
    try:
        r = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        return r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):  # fmt: skip
        log.warning(
            "Tool unavailable: %s (%s) -- dependent suites will fail naturally.",
            name,
            " ".join(cmd),
        )
        return False


def _find_cmd(names: list[str]) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def _current_python() -> str:
    return sys.executable


# ---------------------------------------------------------------------------
# Subprocess -- capture stdout+stderr, process-tree kill on timeout
# ---------------------------------------------------------------------------


def _kill_proc_tree(pid: int) -> None:
    """Kill a process and all its descendants.

    On Windows uses ``taskkill /F /T`` which also closes inherited pipe handles
    held by grandchild processes (MSBuild workers, vitest node, etc.).
    On Unix sends SIGKILL to the process group.
    """
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        import signal

        with contextlib.suppress(ProcessLookupError):
            os.killpg(os.getpgid(pid), signal.SIGKILL)


def _run_captured(
    cmd: list[str],
    *,
    cwd: Path,
    timeout: int = SUITE_TIMEOUT,
    env: dict | None = None,
    label: str = "",
) -> tuple[int, str]:
    """
    Run *cmd* in *cwd* capturing stdout+stderr combined.
    Returns (returncode, combined_text).

    Uses Popen + communicate() with a secondary tree-kill on timeout.
    This avoids the Windows deadlock where grandchild processes (MSBuild workers,
    vitest/node) hold inherited pipe handles open after the parent exits, causing
    communicate() to block indefinitely.
    """
    display = label or " ".join(str(c) for c in cmd[:6])
    header = f"\u25b6 {display}  [cwd={cwd}]"
    sep = "\u2500" * min(len(header), 78)
    preamble = f"{header}\n{sep}\n"

    run_env = dict(env) if env is not None else os.environ.copy()
    # Child Python runners on Windows otherwise emit text through the active
    # code page while this orchestrator decodes captured output as UTF-8.
    run_env.setdefault("PYTHONIOENCODING", "utf-8")
    run_env.setdefault("PYTHONUTF8", "1")
    # Keep common tool caches/homes inside the repository workspace. This avoids
    # false failures on locked-down Windows agents where user-profile caches
    # such as .dotnet or npm-cache are not writable.
    _RUNNER_ENV_DIR.mkdir(parents=True, exist_ok=True)
    run_env.setdefault("DOTNET_SKIP_FIRST_TIME_EXPERIENCE", "1")
    run_env.setdefault("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
    run_env.setdefault("DOTNET_NOLOGO", "1")
    run_env.setdefault("DOTNET_ADD_GLOBAL_TOOLS_TO_PATH", "0")
    run_env.setdefault("DOTNET_GENERATE_ASPNET_CERTIFICATE", "false")
    run_env.setdefault("MSBUILDDISABLENODEREUSE", "1")
    run_env.setdefault("UseSharedCompilation", "false")
    run_env.setdefault("npm_config_cache", str(_RUNNER_ENV_DIR / "npm-cache"))
    run_env.setdefault("npm_config_update_notifier", "false")
    run_env.setdefault("PIP_CACHE_DIR", str(_RUNNER_ENV_DIR / "pip-cache"))

    # On Unix, place the child in its own session so killpg can reach the tree.
    popen_kwargs: dict = {}
    if not IS_WINDOWS:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(
            [str(c) for c in cmd],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            env=run_env,
            **popen_kwargs,
        )
    except FileNotFoundError:
        return 1, preamble + f"[ERROR: command not found: {cmd[0]}]\n"

    def _decode(b):
        if b is None:
            return ""
        return b.decode("utf-8", errors="replace")

    try:
        raw_out, raw_err = proc.communicate(timeout=timeout)
        body = _decode(raw_out)
        err_text = _decode(raw_err)
        if err_text:
            body += "\n[stderr]\n" + err_text
        return proc.returncode, preamble + body

    except subprocess.TimeoutExpired:
        # Kill the whole tree so grandchild processes release pipe handles
        _kill_proc_tree(proc.pid)
        try:
            raw_out, raw_err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            raw_out, raw_err = None, None
        body = _decode(raw_out) + f"\n[TIMEOUT after {timeout}s -- process tree killed]\n"
        err_text = _decode(raw_err)
        if err_text:
            body += "\n[stderr]\n" + err_text
        return 1, preamble + body


def _emit_suite_output(result: SuiteResult) -> None:
    """Print captured suite output atomically (no interleaving with other suites)."""
    if result.output:
        sys.stdout.write(result.output)
        if not result.output.endswith("\n"):
            sys.stdout.write("\n")
    _result_line(
        result.ok,
        result.skipped,
        result.name,
        result.duration,
        note=" | ".join(result.notes) if result.notes else "",
        incomplete=result.incomplete,
    )
    sys.stdout.flush()


def _parse_suite_counts(text: str) -> str:
    """Return the most informative test-count string from sub-runner captured output.

    Handles common output formats:
      - pytest:  "1298 passed, 267 skipped, 2 xfailed in 409.92s"
      - pytest:  "2 failed, 795 passed in 22.26s"
      - C# dotnet test:  "Failed: 0, Passed: 800, Skipped: 0, Total: 800"
      - Vitest raw:  "Tests  152 passed (152)"
      - Node sub-runner:  "[PHASE 1] Vitest (unit) .... PASS (299/299)"
      - Playwright:  "1 failed" + "64 passed (2.0m)"
      - smoke runners:  "10/10 passed"
      - static runners:  "Checks: 7 passed, 0 failed, 2 skipped"
    For suites that run both Python and JS (Web Client), combines both counts.
    """
    text = _strip_ansi(text).replace("\r", "\n")
    _WORD = r"(?:passed|failed|error|errors|skipped|xfailed|xpassed|warnings?|deselected)"

    def _normalise_snippet(snippet: str) -> tuple[int, str]:
        parts: list[str] = []
        total = 0
        for count, word in re.findall(rf"(\d+)\s+({_WORD})\b", snippet):
            value = int(count)
            if value == 0:
                continue
            total += value
            parts.append(f"{value} {word}")
        return total, ", ".join(parts)

    best: tuple[int, str] = (0, "")
    for m in re.finditer(rf"((?:\d+\s+{_WORD})(?:,\s*\d+\s+{_WORD})*)\s+in\s+[\d.]+s", text):
        snippet = m.group(1)
        total, clean = _normalise_snippet(snippet)
        if total > best[0]:
            best = (total, clean)
    py_counts = best[1]

    # Raw vitest output: "Tests  152 passed (152)"
    vm = re.search(r"\bTests\s+(\d+) passed", text)
    # Node sub-runner summary: "[PHASE 1] Vitest (unit) .... PASS (299/299)"
    vnm = re.search(r"Vitest \(unit\).*?PASS \((\d+)/\d+\)", text)
    js_counts = f"{vm.group(1)} passed" if vm else f"{vnm.group(1)} passed" if vnm else ""

    if py_counts and js_counts:
        return f"{py_counts} (py), {js_counts} (js)"
    if py_counts:
        return py_counts
    if js_counts:
        return js_counts

    cs_passed = re.search(r"Passed:\s*(\d+)", text)
    if cs_passed:
        cs_failed = re.search(r"Failed:\s*(\d+)", text)
        cs_skipped = re.search(r"Skipped:\s*(\d+)", text)
        parts = [f"{cs_passed.group(1)} passed"]
        if cs_failed and cs_failed.group(1) != "0":
            parts.append(f"{cs_failed.group(1)} failed")
        if cs_skipped and cs_skipped.group(1) != "0":
            parts.append(f"{cs_skipped.group(1)} skipped")
        return ", ".join(parts)

    generic_best: tuple[int, str] = (0, "")
    for pattern in (
        rf"\bChecks:\s*((?:\d+\s+{_WORD})(?:,\s*\d+\s+{_WORD})*)",
        rf"\bResult:\s+\w+\s+((?:\d+\s+{_WORD})(?:,\s*\d+\s+{_WORD})*)",
    ):
        for m in re.finditer(pattern, text):
            total, clean = _normalise_snippet(m.group(1))
            if clean and total > generic_best[0]:
                generic_best = (total, clean)
    if generic_best[1]:
        return generic_best[1]

    playwright_parts: list[str] = []
    for word in ("failed", "passed", "skipped"):
        match = re.search(rf"^\s*(\d+)\s+{word}\b", text, flags=re.MULTILINE)
        if match and match.group(1) != "0":
            playwright_parts.append(f"{match.group(1)} {word}")
    if playwright_parts:
        return ", ".join(playwright_parts)

    fraction_passed = re.search(r"\b(\d+)/(\d+)\s+passed\b", text)
    if fraction_passed:
        passed_text, total_text = fraction_passed.groups()
        return (
            f"{passed_text} passed"
            if passed_text == total_text
            else f"{passed_text}/{total_text} passed"
        )

    # Stage-result lines from child runners such as Web Client Docker smoke.
    # These are checks, not executable tests, so keep them out of aggregate
    # test totals by using "check(s)" instead of the test-outcome words.
    stage_records = _parse_child_stage_records(text)
    if stage_records:
        pass_checks = sum(1 for status, *_ in stage_records if status == "PASS")
        fail_checks = sum(1 for status, *_ in stage_records if status == "FAIL")
        skip_checks = sum(1 for status, *_ in stage_records if status == "SKIP")
        return _format_stage_check_counts(pass_checks, fail_checks, skip_checks)

    return ""


_OPTIONAL_CHILD_STAGES: frozenset[str] = frozenset(
    {
        "npm-install",
        "pip-install",
        "playwright-install",
        "private-module-static",
        "private-envelope-performance",
    }
)

_STAGE_SUMMARY_LINE_RE = re.compile(r"^\s*\[(PASS|FAIL|SKIP)\]\s+(\S+)\s+exit=(-?\d+)\b")
_STAGE_BARE_LINE_RE = re.compile(r"^\s*\[(PASS|FAIL|SKIP)\]\s+(\S+)")
_STAGE_NOTE_LINE_RE = re.compile(r"^\s+\^\s+(.+?)\s*$")
_RESULT_VERDICT_RE = re.compile(r"^\s*Result:\s+(PASS|FAIL|INCOMPLETE)\b", re.MULTILINE)
_KEYVAL_COUNTS_RE = re.compile(
    r"\bpassed=(\d+)\b.*?\bfailed=(\d+)\b(?:.*?\bincomplete=(\d+)\b)?.*?\bskipped=(\d+)\b"
)
_SUMMARY_WORD = r"(?:passed|failed|error|errors|skipped|xfailed|xpassed|warnings?|deselected)"
_PYTEST_SUMMARY_LINE_RE = re.compile(
    rf"^\s*(?:=+\s+)?((?:\d+\s+{_SUMMARY_WORD})(?:,\s*\d+\s+{_SUMMARY_WORD})*)"
    r"\s+in\s+[\d.]+s(?:\s+\([^)]+\))?(?:\s+=+)?\s*$",
    re.MULTILINE,
)
_NONZERO_FAIL_WORD_RE = re.compile(r"\b[1-9]\d*\s+(?:failed|errors?)\b")
_VITEST_FAIL_LINE_RE = re.compile(
    r"^\s*(?:Tests|Test Files)\s+.*\b[1-9]\d*\s+failed\b",
    re.MULTILINE,
)
_CSHARP_FAIL_LINE_RE = re.compile(
    r"^\s*(?:Failed!\s*-\s*Failed:\s*[1-9]\d*,|Passed:\s*\d+,\s*Failed:\s*[1-9]\d*\b|Failed:\s*[1-9]\d*\s*$)",
    re.MULTILINE,
)
_GENERIC_FAIL_LINE_RE = re.compile(
    r"^\s*(?:Checks:|Result:\s+\w+)\s+.*(?<!=)\b[1-9]\d*\s+(?:failed|errors?)\b(?!\s*=)",
    re.MULTILINE,
)
_PLAYWRIGHT_FAIL_LINE_RE = re.compile(
    r"^\s*[1-9]\d*\s+failed(?:\s+\([\d.]+[ms]+\))?\s*$",
    re.MULTILINE,
)
_KEYVAL_FAIL_LINE_RE = re.compile(
    r"^\s*(?:Result:\s+\w+\s+|Summary:\s+)?passed=\d+\b.*?\bfailed=[1-9]\d*\b",
    re.MULTILINE,
)
_SOME_TESTS_FAILED_LINE_RE = re.compile(
    r"^\s*(?:[❌✖✗!]\s*)?SOME TESTS FAILED\b",
    re.MULTILINE,
)


def _output_has_failure_summary(clean_out: str) -> bool:
    """Return True if ANY anchored test-runner summary line in *clean_out* reports failures/errors.

    Unlike ``_parse_suite_counts()`` (which chooses one display summary), this
    scans every anchored pytest, Vitest, dotnet, Playwright, and runner summary
    line so a larger passing summary cannot mask a smaller failing summary while
    ignoring mid-sentence diagnostic log lines and retried ``1 flaky`` output.
    """
    for match in _PYTEST_SUMMARY_LINE_RE.finditer(clean_out):
        if _NONZERO_FAIL_WORD_RE.search(match.group(1)):
            return True
    return any(
        pattern.search(clean_out)
        for pattern in (
            _VITEST_FAIL_LINE_RE,
            _CSHARP_FAIL_LINE_RE,
            _GENERIC_FAIL_LINE_RE,
            _PLAYWRIGHT_FAIL_LINE_RE,
            _KEYVAL_FAIL_LINE_RE,
        )
    )


def _format_stage_check_counts(passed: int, failed: int, skipped: int) -> str:
    """Format child runner stage counts using check(s), separate from test totals."""
    check_parts: list[str] = []
    if passed:
        noun = "check" if passed == 1 else "checks"
        check_parts.append(f"{passed} {noun} passed")
    if failed:
        noun = "check" if failed == 1 else "checks"
        check_parts.append(f"{failed} {noun} failed")
    if skipped:
        noun = "check" if skipped == 1 else "checks"
        check_parts.append(f"{skipped} {noun} skipped")
    return ", ".join(check_parts)


def _parse_child_stage_records(text: str) -> list[tuple[str, str, int | None, list[str]]]:
    """Extract child runner stage records ``(status, name, exit_code, notes)``.

    Prefers structured summary lines carrying ``exit=<rc>`` so mid-run log tags
    do not double-count against the child runner's summary table.
    """
    clean_lines = _strip_ansi(text).replace("\r", "\n").splitlines()

    def _scan(require_exit: bool) -> list[tuple[str, str, int | None, list[str]]]:
        pattern = _STAGE_SUMMARY_LINE_RE if require_exit else _STAGE_BARE_LINE_RE
        records: list[tuple[str, str, int | None, list[str]]] = []
        for line in clean_lines:
            match = pattern.match(line)
            if match:
                status = match.group(1)
                stage_name = match.group(2)
                exit_code = int(match.group(3)) if require_exit else None
                records.append((status, stage_name, exit_code, []))
                continue
            note_match = _STAGE_NOTE_LINE_RE.match(line)
            if note_match and records:
                records[-1][3].append(note_match.group(1))
        return records

    summary_records = _scan(require_exit=True)
    if summary_records:
        return summary_records
    return _scan(require_exit=False)


_WEB_CLIENT_FLAG_CONTRACTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "--docker-unit-only": ("docker-unit-only", ("docker-unit",)),
    "--docker-smoke-only": ("docker-smoke-only", ("docker-smoke",)),
    "--docker-only": ("docker-only", ("docker-unit", "docker-smoke")),
    "--performance-only": ("performance-only", ("private-envelope-performance",)),
    "--phase1-python": ("phase1-python", ("python-lint", "python-unit", "infra-lint")),
    "--phase1-js": ("phase1-js", ("js-lint", "js-unit")),
    "--phase1": ("phase1", ("python-lint", "python-unit", "js-lint", "js-unit")),
    "--python-opcua-only": ("target-only", ("python-opcua",)),
    "--python-backend-only": ("target-only", ("python-backend",)),
    "--python-lifecycle-only": ("target-only", ("python-lifecycle",)),
    "--playwright-smoke-only": ("target-only", ("playwright-smoke",)),
    "--playwright-features-only": ("target-only", ("playwright-features",)),
    "--playwright-regression-only": ("target-only", ("playwright-regression",)),
    "--compatibility-smoke-only": ("target-only", ("playwright-compatibility-smoke",)),
}


def _expected_child_contract(
    runner_dir: Path,
    phase_args: list[str],
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Return ``(expected_runner, expected_mode, expected_stages)`` for delegation."""
    if runner_dir == WEB_CLIENT_DIR:
        for flag in phase_args:
            contract = _WEB_CLIENT_FLAG_CONTRACTS.get(flag)
            if contract is not None:
                mode, stages = contract
                return "web-client", mode, stages
        return "web-client", None, ()
    return None, None, ()


def _read_child_result_file(
    path: Path,
    *,
    expected_token: str,
    expected_runner: str | None = None,
    expected_mode: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read and validate a per-invocation structured child result JSON file.

    Returns ``(payload, None)`` when valid, ``(None, None)`` when the child did
    not emit the optional structured file, or ``(None, error_reason)`` when the
    file exists but is malformed, stale, mismatched, or internally contradictory.
    """
    if not path.exists():
        return None, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed child result artifact: {exc}"
    if not isinstance(raw, dict):
        return None, "malformed child result artifact: root JSON value must be an object"
    if raw.get("schema_version") != 1:
        return None, f"unsupported child result schema_version: {raw.get('schema_version')!r}"
    if raw.get("run_token") != expected_token:
        return None, "stale or mismatched child result run_token"
    runner_name = raw.get("runner")
    if not isinstance(runner_name, str) or not runner_name.strip():
        return None, "malformed child result artifact: missing runner name"
    if expected_runner is not None and runner_name != expected_runner:
        return None, (
            f"child result runner mismatch: expected {expected_runner!r}, got {runner_name!r}"
        )
    mode_name = raw.get("mode")
    if not isinstance(mode_name, str) or not mode_name.strip():
        return None, "malformed child result artifact: missing mode"
    if expected_mode is not None and mode_name != expected_mode:
        return None, f"child result mode mismatch: expected {expected_mode!r}, got {mode_name!r}"
    status = raw.get("status")
    if status not in {"passed", "failed", "skipped", "incomplete"}:
        return None, f"invalid child result status: {status!r}"
    exit_code = raw.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        return None, f"invalid child result exit_code: {exit_code!r}"
    stages = raw.get("stages")
    if not isinstance(stages, list):
        return None, "malformed child result artifact: stages must be a list"
    for stage in stages:
        if not isinstance(stage, dict):
            return None, "malformed child result artifact: stage entry must be an object"
        stage_name = stage.get("name")
        if not isinstance(stage_name, str) or not stage_name.strip():
            return None, "malformed child result artifact: stage missing name"
        stage_status = stage.get("status")
        if stage_status not in {"passed", "failed", "skipped"}:
            return None, f"invalid child stage status: {stage_status!r}"
        stage_rc = stage.get("exit_code")
        if isinstance(stage_rc, bool) or not isinstance(stage_rc, int):
            return None, (
                f"malformed child result artifact: stage {stage_name!r} missing integer exit_code"
            )
        if stage_status in {"passed", "skipped"} and stage_rc != 0:
            return None, (
                f"contradictory child stage {stage_name!r}: "
                f"status={stage_status!r} with exit_code={stage_rc}"
            )
        if stage_status == "failed" and stage_rc == 0:
            return None, (
                f"contradictory child stage {stage_name!r}: status='failed' with exit_code=0"
            )
        stage_notes = stage.get("notes", [])
        if not isinstance(stage_notes, list) or not all(isinstance(n, str) for n in stage_notes):
            return None, "malformed child result artifact: stage notes must be a list of strings"
        if "optional" in stage and not isinstance(stage["optional"], bool):
            return None, "malformed child result artifact: stage optional must be a boolean"
    return raw, None


def _format_stage_notes(stages: list[dict[str, Any]], *, fallback_label: str) -> list[str]:
    notes: list[str] = []
    for stage in stages:
        stage_name = str(stage["name"])
        stage_notes = [n.strip() for n in stage.get("notes", []) if n.strip()]
        if stage_notes:
            notes.append(f"{stage_name}: {', '.join(stage_notes)}")
        else:
            notes.append(f"{stage_name}: {fallback_label}")
    return notes


def _resolve_delegated_outcome(
    *,
    name: str,
    rc: int,
    out: str,
    duration: float,
    structured: dict[str, Any] | None,
    structured_error: str | None,
    expected_stages: tuple[str, ...] = (),
    require_structured: bool = False,
) -> SuiteResult:
    """Resolve delegated child execution into a strict 4-state SuiteResult.

    Enforces failure precedence, rejects stale/malformed artifacts and
    contradictory zero-exit outputs, validates expected target stages and
    per-stage exit codes, preserves stage vs executable test counts, and never
    turns unknown or unexecuted status into PASS.
    """
    clean_out = _strip_ansi(out).replace("\r", "\n")
    raw_counts = _parse_suite_counts(out)
    cov = _parse_suite_coverage(out)
    if cov and raw_counts and "coverage" not in raw_counts:
        raw_counts = f"{raw_counts}; {cov} coverage"
    counts = _clarify_suite_counts(name, raw_counts)

    if structured_error is not None:
        if rc != 0:
            return SuiteResult(
                name=name,
                ok=False,
                duration=duration,
                output=out,
                counts=counts,
                notes=[structured_error],
            )
        return SuiteResult(
            name=name,
            ok=True,
            incomplete=True,
            duration=duration,
            output=out,
            counts=counts,
            notes=[structured_error],
        )

    stage_records = _parse_child_stage_records(out)
    verdict_matches = _RESULT_VERDICT_RE.findall(clean_out)
    final_verdict = verdict_matches[-1] if verdict_matches else None
    outcome_counts = _test_outcome_counts_from_detail(counts)

    if structured is not None:
        stages = structured["stages"]
        passed_stages = [s for s in stages if s["status"] == "passed"]
        failed_stages = [s for s in stages if s["status"] == "failed"]
        skipped_stages = [s for s in stages if s["status"] == "skipped"]
        required_skipped = [s for s in skipped_stages if not s.get("optional", False)]
        stage_by_name = {str(s["name"]): s for s in stages}
        structured_status = str(structured["status"])
        structured_rc = int(structured["exit_code"])

        # Keep executable test counts when present; otherwise use stage check counts.
        if not counts or not outcome_counts:
            stage_counts = _format_stage_check_counts(
                len(passed_stages), len(failed_stages), len(skipped_stages)
            )
            if stage_counts:
                counts = stage_counts

        log_has_fail_stage = any(status == "FAIL" for status, *_ in stage_records)
        log_has_failure = (
            log_has_fail_stage
            or final_verdict == "FAIL"
            or bool(_SOME_TESTS_FAILED_LINE_RE.search(clean_out))
            or outcome_counts["failed"] > 0
            or outcome_counts["errors"] > 0
            or _output_has_failure_summary(clean_out)
        )
        nonzero_stage_rc = any(int(s["exit_code"]) != 0 for s in stages)
        # Standalone child runners exit nonzero on skipped/incomplete so CI fails,
        # while recording status="skipped"/"incomplete" and matching exit_code.
        coordinated_nonpass_exit = (
            rc != 0
            and rc == structured_rc
            and structured_status in {"skipped", "incomplete"}
            and not failed_stages
            and not nonzero_stage_rc
            and not log_has_failure
        )
        if (
            structured_status == "failed"
            or failed_stages
            or nonzero_stage_rc
            or log_has_failure
            or (rc != 0 and not coordinated_nonpass_exit)
            or (rc == 0 and structured_rc != 0)
        ):
            notes = _format_stage_notes(failed_stages, fallback_label="failed")
            if log_has_failure and structured_status != "failed" and not failed_stages:
                notes.append(
                    "contradictory child output: "
                    "failure reported in output despite structured result"
                )
            elif rc == 0:
                notes.append("contradictory child output: failure reported despite exit code 0")
            elif structured_status == "passed" and rc != 0:
                notes.append(f"contradictory child output: status='passed' despite exit code {rc}")
            elif rc != structured_rc:
                notes.append(
                    "contradictory child output: "
                    f"process exit {rc} != artifact exit {structured_rc}"
                )
            return SuiteResult(
                name=name,
                ok=False,
                duration=duration,
                output=out,
                counts=counts,
                notes=notes,
            )

        if not stages:
            return SuiteResult(
                name=name,
                ok=True,
                incomplete=True,
                duration=duration,
                output=out,
                counts=counts,
                notes=["child runner reported 0 stages"],
            )

        missing_targets = [target for target in expected_stages if target not in stage_by_name]
        if missing_targets:
            return SuiteResult(
                name=name,
                ok=True,
                incomplete=True,
                duration=duration,
                output=out,
                counts=counts,
                notes=[f"missing expected target stage(s): {', '.join(missing_targets)}"],
            )

        skipped_targets = [
            stage_by_name[target]
            for target in expected_stages
            if stage_by_name[target]["status"] == "skipped"
        ]

        if not passed_stages and skipped_stages:
            notes = _format_stage_notes(skipped_stages, fallback_label="skipped")
            if structured_status == "passed":
                notes.append("contradictory child output: status='passed' with only skipped stages")
                return SuiteResult(
                    name=name,
                    ok=True,
                    incomplete=True,
                    duration=duration,
                    output=out,
                    counts=counts,
                    notes=notes,
                )
            return SuiteResult(
                name=name,
                ok=True,
                skipped=True,
                duration=duration,
                output=out,
                counts=counts,
                notes=notes,
            )

        if required_skipped or skipped_targets or structured_status == "incomplete":
            combined_skipped = required_skipped or skipped_targets
            notes = _format_stage_notes(combined_skipped, fallback_label="skipped")
            if not notes:
                notes = ["child runner reported incomplete execution"]
            return SuiteResult(
                name=name,
                ok=True,
                incomplete=True,
                duration=duration,
                output=out,
                counts=counts,
                notes=notes,
            )

        if structured_status == "skipped":
            return SuiteResult(
                name=name,
                ok=True,
                incomplete=True,
                duration=duration,
                output=out,
                counts=counts,
                notes=["contradictory child output: status='skipped' despite passed stages"],
            )

        if (
            final_verdict == "INCOMPLETE"
            or "ALL STAGES SKIPPED" in clean_out
            or "INCOMPLETE —" in clean_out
        ):
            return SuiteResult(
                name=name,
                ok=True,
                incomplete=True,
                duration=duration,
                output=out,
                counts=counts,
                notes=[
                    "contradictory child output: non-pass summary verdict despite structured PASS"
                ],
            )

        return SuiteResult(
            name=name,
            ok=True,
            duration=duration,
            output=out,
            counts=counts,
        )

    # Fallback path when the child runner does not emit IJT_CHILD_RESULT_FILE.
    if rc != 0:
        notes = ["missing required child result artifact"] if require_structured else []
        return SuiteResult(
            name=name,
            ok=False,
            duration=duration,
            output=out,
            counts=counts,
            notes=notes,
        )

    fail_records = [rec for rec in stage_records if rec[0] == "FAIL"]
    pass_records = [rec for rec in stage_records if rec[0] == "PASS"]
    skip_records = [rec for rec in stage_records if rec[0] == "SKIP"]

    # Contradictory zero-exit failure checks (failure takes precedence over incomplete).
    if (
        fail_records
        or final_verdict == "FAIL"
        or bool(_SOME_TESTS_FAILED_LINE_RE.search(clean_out))
        or outcome_counts["failed"] > 0
        or outcome_counts["errors"] > 0
        or _output_has_failure_summary(clean_out)
    ):
        fail_notes = [
            f"{stage}: {', '.join(snotes)}" if snotes else f"{stage}: failed"
            for _, stage, _, snotes in fail_records
        ]
        if require_structured:
            fail_notes.append("missing required child result artifact")
        fail_notes.append("contradictory child output: failure reported despite exit code 0")
        return SuiteResult(
            name=name,
            ok=False,
            duration=duration,
            output=out,
            counts=counts,
            notes=fail_notes,
        )

    if require_structured:
        return SuiteResult(
            name=name,
            ok=True,
            incomplete=True,
            duration=duration,
            output=out,
            counts=counts,
            notes=["missing required child result artifact"],
        )

    if final_verdict == "INCOMPLETE":
        return SuiteResult(
            name=name,
            ok=True,
            incomplete=True,
            duration=duration,
            output=out,
            counts=counts,
            notes=["child runner reported INCOMPLETE"],
        )

    if stage_records:
        seen_stage_names = {rec[1] for rec in stage_records}
        missing_targets = [target for target in expected_stages if target not in seen_stage_names]
        if missing_targets:
            return SuiteResult(
                name=name,
                ok=True,
                incomplete=True,
                duration=duration,
                output=out,
                counts=counts,
                notes=[f"missing expected target stage(s): {', '.join(missing_targets)}"],
            )
        if not pass_records and skip_records:
            skip_notes = [
                f"{stage}: {', '.join(snotes)}" if snotes else f"{stage}: skipped"
                for _, stage, _, snotes in skip_records
            ]
            if not counts:
                counts = _format_stage_check_counts(0, 0, len(skip_records))
            return SuiteResult(
                name=name,
                ok=True,
                skipped=True,
                duration=duration,
                output=out,
                counts=counts,
                notes=skip_notes,
            )
        required_skip_records = [
            rec for rec in skip_records if rec[1] not in _OPTIONAL_CHILD_STAGES
        ]
        if required_skip_records:
            skip_notes = [
                f"{stage}: {', '.join(snotes)}" if snotes else f"{stage}: skipped"
                for _, stage, _, snotes in required_skip_records
            ]
            return SuiteResult(
                name=name,
                ok=True,
                incomplete=True,
                duration=duration,
                output=out,
                counts=counts,
                notes=skip_notes,
            )
        return SuiteResult(
            name=name,
            ok=True,
            duration=duration,
            output=out,
            counts=counts,
        )

    if _counts_are_only_skipped(counts):
        return SuiteResult(
            name=name,
            ok=True,
            skipped=True,
            duration=duration,
            output=out,
            counts=counts,
        )

    kv_match = _KEYVAL_COUNTS_RE.search(clean_out)
    if kv_match:
        kv_passed = int(kv_match.group(1))
        kv_failed = int(kv_match.group(2))
        kv_incomplete = int(kv_match.group(3) or 0)
        kv_skipped = int(kv_match.group(4))
        if kv_failed > 0:
            return SuiteResult(
                name=name,
                ok=False,
                duration=duration,
                output=out,
                counts=counts,
                notes=["contradictory child output: failed steps reported despite exit code 0"],
            )
        if kv_incomplete > 0:
            return SuiteResult(
                name=name,
                ok=True,
                incomplete=True,
                duration=duration,
                output=out,
                counts=counts,
                notes=[f"child runner reported {kv_incomplete} incomplete step(s)"],
            )
        if kv_passed == 0 and kv_skipped > 0:
            return SuiteResult(
                name=name,
                ok=True,
                skipped=True,
                duration=duration,
                output=out,
                counts=counts or _format_stage_check_counts(0, 0, kv_skipped),
                notes=["all child runner steps were skipped"],
            )

    has_execution_evidence = bool(
        counts or final_verdict == "PASS" or re.search(r"\.\.\.\s+PASS\b", clean_out)
    )
    if not has_execution_evidence:
        return SuiteResult(
            name=name,
            ok=True,
            incomplete=True,
            duration=duration,
            output=out,
            counts=counts,
            notes=["child exited 0 without verifiable test or stage results"],
        )

    return SuiteResult(
        name=name,
        ok=True,
        duration=duration,
        output=out,
        counts=counts,
    )


_COVERAGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # C# / Node sub-runner step line: "[PHASE 1] Coverage ...... PASS (98.6% (threshold: 95%))"
    re.compile(r"\bCoverage\s*\.{2,}\s*(?:PASS|WARN|FAIL)\s*\(\s*(\d+(?:\.\d+)?)%"),
    # Vitest / Istanbul text-summary: "Lines        : 99.91% ( 4321/4325 )"
    re.compile(r"^\s*Lines\s*:\s*(\d+(?:\.\d+)?)%", re.MULTILINE),
    # pytest-cov fail-under message: "Required test coverage of 95% reached. Total coverage: 99.60%"
    re.compile(r"\bTotal coverage:\s*(\d+(?:\.\d+)?)%"),
    # Python sub-runner step note: "PASS (650 passed in 48.31s; coverage 99.6%)"
    re.compile(r"\bcoverage (\d+(?:\.\d+)?)%"),
)


def _parse_suite_coverage(text: str) -> str | None:
    """Return the gated code coverage percentage from sub-runner output, e.g. "98.6%".

    Each sub-runner computes coverage with its own rules (e.g. C# excludes generated UAModel
    bindings), so the root reads the number the sub-runner reports instead of re-deriving it.
    Patterns are tried in the order of ``_COVERAGE_PATTERNS``; the last match of the first
    matching pattern wins (the final report of the run).
    """
    clean_text = _strip_ansi(text).replace("\r", "\n")
    for pattern in _COVERAGE_PATTERNS:
        matches = pattern.findall(clean_text)
        if matches:
            return f"{float(matches[-1]):.1f}%"
    return None


def _clarify_suite_counts(name: str, counts: str) -> str:
    """Describe intentional selection and optional checks without implying failures."""
    if name == "server-static":
        match = re.fullmatch(r"(\d+) passed, (\d+) skipped", counts)
        if match:
            passed, skipped = match.groups()
            return f"{passed} checks passed; {skipped} optional checks skipped"
    if name == "console-client-live":
        match = re.fullmatch(r"(\d+) passed, (\d+) deselected", counts)
        if match:
            passed, deselected = match.groups()
            return f"{passed} passed; {deselected} security cases excluded"
    return counts


def _count_tests_from_detail(counts: str) -> int:
    """Return executable test total from a parsed Detail cell count string."""
    return sum(_test_outcome_counts_from_detail(counts).values())


def _test_outcome_counts_from_detail(counts: str) -> Counter[str]:
    """Return normalized test outcome counts from a parsed Detail cell."""
    totals: Counter[str] = Counter()
    test_words = r"(?:passed|failed|error|errors|skipped|xfailed|xpassed)"
    for count, word in re.findall(rf"\b(\d+)\s+({test_words})\b", counts):
        key = "errors" if word in {"error", "errors"} else word
        totals[key] += int(count)
    return totals


def _counts_are_only_skipped(counts: str) -> bool:
    """Return True when a child runner reports skipped checks/tests and nothing executed."""
    totals = _test_outcome_counts_from_detail(counts)
    if not totals or totals["skipped"] == 0:
        return False
    return sum(value for key, value in totals.items() if key != "skipped") == 0


def _test_outcome_counts_from_results(results: list[SuiteResult]) -> Counter[str]:
    """Sum parsed test outcome counts across all suites."""
    totals: Counter[str] = Counter()
    for result in results:
        if result.counts:
            totals.update(_test_outcome_counts_from_detail(result.counts))
    return totals


def _count_tests_from_results(results: list[SuiteResult]) -> int:
    """Sum parsed test counts across suites; non-test repo checks contribute zero."""
    return sum(_test_outcome_counts_from_results(results).values())


def _format_total_test_outcomes(totals: Counter[str]) -> str:
    """Return a readable aggregate test-outcome line for the final summary."""
    total = sum(totals.values())
    if not total:
        return "0 total tests reported"
    parts = [
        f"{totals['passed']:,} passed",
        f"{totals['failed']:,} failed",
        f"{totals['errors']:,} errors",
        f"{totals['skipped']:,} skipped",
    ]
    if totals["xfailed"]:
        parts.append(f"{totals['xfailed']:,} xfailed")
    if totals["xpassed"]:
        parts.append(f"{totals['xpassed']:,} xpassed")
    return f"{total:,} total tests; " + ", ".join(parts)


def _delegate_to_runner(
    name: str,
    runner_dir: Path,
    phase_args: list[str],
    label: str,
    extra_env: dict | None = None,
    timeout: int | None = None,
) -> SuiteResult:
    """Delegate a test suite to a sub-project's own run_all_tests.py.

    The sub-project runner is the single source of truth for what that
    sub-project tests.  Calling it here ensures local runs cover CI checks
    or are stricter (ruff, mypy, bandit, npm audit, dotnet format, ...).
    Note: testclient runs full phase1 locally; ci.yml also runs real pytest tests/unit/.
    """
    t0 = time.monotonic()
    runner = runner_dir / "run_all_tests.py"
    if not runner_dir.exists() or not runner.exists():
        return SuiteResult(
            name=name,
            ok=True,
            skipped=True,
            notes=[f"sub-project runner not found: {runner}"],
        )
    env = {**os.environ}
    if extra_env:
        env.update(extra_env)
    if runner_dir == WEB_CLIENT_DIR and (
        not extra_env or "IJT_WEB_TEST_RESULTS_DIR" not in extra_env
    ):
        # Always isolate Web Client test-results per delegated suite so
        # concurrent invocations never wipe each other's JUnit or timing files.
        env["IJT_WEB_TEST_RESULTS_DIR"] = str(WEB_CLIENT_RESULTS_DIR / name)
    if runner_dir == TEST_CLIENT_DIR and os.environ.get("IJT_ROOT_PARALLEL_TARGETS") == "1":
        phase_args = [
            *phase_args,
            "--isolated-run",
            "--no-auto-install-tools",
            "--target-alias",
            name,
        ]
    run_timeout = timeout if timeout is not None else SUITE_TIMEOUT
    expected_runner, expected_mode, expected_stages = _expected_child_contract(
        runner_dir,
        phase_args,
    )
    run_token = uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="ijt_child_result_") as result_dir:
        result_file = Path(result_dir) / "result.json"
        env["IJT_CHILD_RESULT_FILE"] = str(result_file)
        env["IJT_CHILD_RUN_TOKEN"] = run_token
        rc, out = _run_captured(
            [sys.executable, str(runner)] + phase_args,
            cwd=runner_dir,
            label=label,
            env=env,
            timeout=run_timeout,
        )
        structured, structured_error = _read_child_result_file(
            result_file,
            expected_token=run_token,
            expected_runner=expected_runner,
            expected_mode=expected_mode,
        )
    return _resolve_delegated_outcome(
        name=name,
        rc=rc,
        out=out,
        duration=time.monotonic() - t0,
        structured=structured,
        structured_error=structured_error,
        expected_stages=expected_stages,
        require_structured=(expected_runner is not None),
    )


# ---------------------------------------------------------------------------
# Docker / server management
# ---------------------------------------------------------------------------

_native_server_proc: subprocess.Popen | None = None


def _try_native_binary() -> bool:
    """Launch the native OPC UA server binary (no Docker dependency).

    Tries the Windows .exe on Windows, the Linux binary otherwise.
    Returns True if the binary was found and the process was started.
    Sets module-level ``_native_server_proc`` so ``_stop_server`` can clean up.
    """
    global _native_server_proc
    binary = _NATIVE_BINARY_WIN if IS_WINDOWS else _NATIVE_BINARY_LINUX
    if not binary.exists():
        log.info("Native OPC UA binary not found at %s", binary)
        return False
    log.info("Starting OPC UA server binary: %s", binary)
    try:
        _native_server_proc = subprocess.Popen(
            [str(binary)],
            cwd=str(binary.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log.info("OPC UA binary launched (pid=%d).", _native_server_proc.pid)
        return True
    except OSError as exc:
        log.warning("Failed to launch native binary: %s", exc)
        return False


def _ensure_docker_running() -> bool:
    """Ensure Docker daemon is up; on Windows, launch Docker Desktop if needed.

    Returns:
        True if Docker is running, False if unavailable or cannot be started.
        Does NOT exit — caller decides whether to skip or error based on return value.
    """
    docker = _find_cmd(["docker", "docker.exe"])
    if not docker:
        log.warning(
            "docker not found in PATH. "
            "Install Docker Desktop: https://www.docker.com/products/docker-desktop"
        )
        return False

    with contextlib.suppress(Exception):
        r = subprocess.run(
            [docker, "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
        )
        if r.returncode == 0:
            log.info("Docker daemon is running.")
            return True

    if not IS_WINDOWS:
        log.warning("Docker daemon is not running. Please start Docker and retry.")
        return False

    # Windows -- attempt to launch Docker Desktop
    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        / "Docker"
        / "Docker"
        / "Docker Desktop.exe",
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Programs"
        / "Docker"
        / "Docker"
        / "Docker Desktop.exe",
    ]
    exe = next((p for p in candidates if p.exists()), None)
    if not exe:
        log.warning(
            "Docker Desktop not found. Install from: https://www.docker.com/products/docker-desktop"
        )
        return False

    log.info("Launching Docker Desktop: %s", exe)
    subprocess.Popen(
        [str(exe)],
        creationflags=subprocess.DETACHED_PROCESS,
    )

    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        time.sleep(3)
        with contextlib.suppress(Exception):
            r = subprocess.run(
                [docker, "info"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            if r.returncode == 0:
                log.info("Docker Desktop started.")
                return True

    log.warning("Docker Desktop did not start within 60s.")
    return False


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


def _probe_docker_daemon(docker: str) -> tuple[bool, str | None]:
    """Probe Docker daemon liveness with bounded retries and diagnostic capture."""
    last_diag: str | None = None
    for attempt in range(1, _DOCKER_PROBE_ATTEMPTS + 1):
        try:
            result = subprocess.run(
                [docker, "info"],
                capture_output=True,
                text=True,
                timeout=_DOCKER_PROBE_TIMEOUT_SECONDS,
                check=False,
            )
        except FileNotFoundError as exc:
            return False, f"docker executable not found: {exc}"
        except subprocess.TimeoutExpired:
            last_diag = (
                f"docker info timed out after {_DOCKER_PROBE_TIMEOUT_SECONDS}s "
                f"(attempt {attempt}/{_DOCKER_PROBE_ATTEMPTS})"
            )
        except OSError as exc:
            last_diag = f"docker info OS error: {exc}"
        else:
            if result.returncode == 0:
                return True, None
            snippet = _summarize_subprocess_error(result)
            last_diag = (
                f"docker info exited {result.returncode}: {snippet}"
                if snippet
                else f"docker info exited {result.returncode}"
            )
        if attempt < _DOCKER_PROBE_ATTEMPTS:
            time.sleep(0.5 * attempt)
    return False, last_diag


def _docker_daemon_running(docker: str) -> bool:
    running, diag = _probe_docker_daemon(docker)
    _DOCKER_PROBE_DIAG.daemon = diag
    return running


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
    """Return Docker daemon OSType (linux/windows) when the daemon responds."""
    ostype, diag = _probe_docker_engine_ostype(docker)
    _DOCKER_PROBE_DIAG.ostype = diag
    return ostype


def _docker_linux_engine_skip_note(docker: str) -> str | None:
    """Return a skip reason when Docker cannot build Linux images locally."""
    _DOCKER_PROBE_DIAG.ostype = None
    ostype = _docker_engine_ostype(docker)
    if ostype == "linux":
        return None
    if ostype == "windows":
        return (
            "Docker is running Windows containers; switch Docker Desktop to "
            "Linux containers before running Linux-image suites"
        )
    if ostype is not None:
        return f"Docker daemon reported unexpected OSType: {ostype!r}"
    diag = getattr(_DOCKER_PROBE_DIAG, "ostype", None)
    if diag:
        return f"Docker daemon OSType could not be determined ({diag})"
    return "Docker daemon OSType could not be determined"


def _docker_linux_preflight(docker: str) -> tuple[str | None, bool]:
    """Check Docker daemon and Linux engine while holding the shared CLI lock.

    Returns ``(note, is_lock_error)``. ``note`` is None when ready.
    """
    try:
        with _docker_cli_exclusive():
            _DOCKER_PROBE_DIAG.daemon = None
            if not _docker_daemon_running(docker):
                diag = getattr(_DOCKER_PROBE_DIAG, "daemon", None)
                note = (
                    f"Docker daemon not running ({diag})" if diag else "Docker daemon not running"
                )
                return note, False
            return _docker_linux_engine_skip_note(docker), False
    except RuntimeError as exc:
        return f"docker CLI lock unavailable: {exc}", True


def _start_server(no_rebuild: bool = False) -> bool | None:
    """Start the OPC UA server. Tries native binary first, Docker as fallback.

    Resolution order:
      1. Server already running on OPCUA_PORT → return False (no-op).
      2. Native binary (Windows .exe / Linux ELF) → fastest, no Docker needed.
      3. Docker compose up → cross-platform fallback.

    Returns:
        True if *this call* started something (caller must call ``_stop_server``).
        False if the server was already running.
        None if Docker is not available and native binary failed (skip the test suite).
    Raises SystemExit only if Docker is chosen and compose command fails catastrophically.
    """
    # 1. Already running?
    if _wait_for_port(OPCUA_PORT, timeout=3, missing_ok=True):
        log.info("OPC UA server already running on port %d — skipping start.", OPCUA_PORT)
        return False

    # 2. Native binary (preferred — no Docker dependency)
    if _try_native_binary():
        return True

    # 3. Docker fallback
    log.info("Native binary not available — using Docker.")
    if not _ensure_docker_running():
        log.warning(
            "Docker is not available and native binary failed. "
            "Returning None to allow test suite to skip gracefully."
        )
        return None

    docker = _find_cmd(["docker", "docker.exe"])
    if not docker:
        log.error("Docker binary disappeared after _ensure_docker_running succeeded.")
        sys.exit(1)
    build_flag = "--no-build" if no_rebuild else "--build"
    log.info("Starting OPC UA server: docker compose up -d %s", build_flag)
    rc = subprocess.run(
        [docker, "compose", "up", "-d", build_flag],
        cwd=str(SERVER_DIR),
    ).returncode
    if rc != 0:
        log.error("docker compose up failed (exit=%d).", rc)
        sys.exit(1)
    return True


def _wait_for_port(port: int = OPCUA_PORT, timeout: int = 90, *, missing_ok: bool = False) -> bool:
    """TCP probe; returns True once the port accepts connections."""
    log.info("Waiting for OPC UA server on port %d (timeout=%ds)...", port, timeout)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2.0):
                log.info("Server ready on port %d.", port)
                return True
        except OSError:
            time.sleep(2)
    if missing_ok:
        log.info("No existing OPC UA server detected on port %d; starting one now.", port)
    else:
        log.error("Server did not become ready on port %d within %ds.", port, timeout)
    return False


def _stop_server() -> None:
    """Stop the OPC UA server — handles both native binary and Docker."""
    global _native_server_proc
    if _native_server_proc is not None:
        log.info("Stopping OPC UA server binary (pid=%d)...", _native_server_proc.pid)
        try:
            if _native_server_proc.poll() is None:
                _native_server_proc.terminate()
                try:
                    _native_server_proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    _native_server_proc.kill()
                    _native_server_proc.wait(timeout=5)
        except OSError as exc:
            log.warning("Error stopping server process: %s", exc)
        _native_server_proc = None
        log.info("OPC UA server binary stopped.")
        return

    # Docker path
    docker = _find_cmd(["docker", "docker.exe"])
    if not docker:
        return
    log.info("Stopping OPC UA server (docker compose down)...")
    subprocess.run(
        [docker, "compose", "down"],
        cwd=str(SERVER_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    log.info("Server stopped.")


# ---------------------------------------------------------------------------
# Client venv management
# ---------------------------------------------------------------------------


def _ensure_client_venv(client_dir: Path, outputs: list[str]) -> Path:
    """Ensure *client_dir/.venv* exists and requirements are installed.

    Returns the path to the venv Python interpreter.  All install output is
    appended to *outputs* so it flows into the parent SuiteResult.

    This is used by Phase 2 suites so the root runner can call pytest directly
    inside each client's isolated environment — avoiding the subprocess-chain
    deadlock where a client runner's ``_relaunch_under_venv()`` call would
    create a grandchild process that holds inherited stdout/stderr pipe
    write-handles after the intermediate process exits (Windows P_OVERLAY).
    """
    venv_dir = client_dir / ".venv"
    venv_py = venv_dir / "Scripts" / "python.exe" if IS_WINDOWS else venv_dir / "bin" / "python"

    if not venv_py.exists():
        log.info("[venv] Creating %s/.venv ...", client_dir.name)
        rc, out = _run_captured(
            [sys.executable, "-m", "venv", str(venv_dir)],
            cwd=client_dir,
            label=f"venv create ({client_dir.name})",
            timeout=120,
        )
        outputs.append(out)
        if rc != 0:
            log.error("[venv] Failed to create venv for %s", client_dir.name)
            return Path(sys.executable)  # fallback — suite will likely fail naturally

    # Install from requirements.txt then requirements-dev.txt (if they exist).
    # `--pre` is kept harmlessly so future tagged pre-release overrides still
    # work. asyncua itself is pinned by repo-root constraints.txt.
    for req_name in ("requirements.txt", "requirements-dev.txt"):
        req_path = client_dir / req_name
        if req_path.exists():
            rc, out = _run_captured(
                [
                    str(venv_py),
                    "-m",
                    "pip",
                    "install",
                    "--quiet",
                    "--disable-pip-version-check",
                    "--pre",
                    *_pip_constraint_args(),
                    "-r",
                    str(req_path),
                ],
                cwd=client_dir,
                label=f"pip install {req_name} ({client_dir.name})",
                timeout=300,
            )
            outputs.append(out)
            if rc != 0:
                log.error(
                    "[venv] pip install %s failed (exit %d) for %s",
                    req_name,
                    rc,
                    client_dir.name,
                )
                raise RuntimeError(
                    f"pip install {req_name} failed with exit {rc} for {client_dir.name}"
                )

    return venv_py


# ---------------------------------------------------------------------------
# Dotnet environment helper
# ---------------------------------------------------------------------------


def _dotnet_env(**extra: str) -> dict:
    """
    Return an os.environ copy with settings that prevent the Roslyn compiler
    server (VBCSCompiler) from persisting after the build.

    Without ``UseSharedCompilation=false``, VBCSCompiler inherits the
    stdout/stderr pipe write-handle and keeps it open after dotnet exits,
    causing Popen.communicate() to block indefinitely.  Setting this property
    forces each build to use a fresh csc.exe instance that exits on completion.
    """
    return {
        **os.environ,
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "MSBUILDDISABLENODEREUSE": "1",
        "UseSharedCompilation": "false",
        **extra,
    }


# ---------------------------------------------------------------------------
# GHA workflow validation -- Phase 1 root-level checks
# ---------------------------------------------------------------------------

# Known minimum major versions — update this dict when actions release new majors
_ACTION_MIN_VERSIONS = {
    "actions/checkout": 6,
    "actions/setup-python": 6,
    "actions/setup-node": 6,
    "actions/setup-dotnet": 4,
    "actions/cache": 4,
    "actions/upload-artifact": 7,
    "actions/download-artifact": 8,
    "docker/build-push-action": 7,
    "docker/login-action": 3,
    "docker/setup-buildx-action": 4,
    "docker/metadata-action": 5,
    "github/codeql-action/analyze": 3,
    "github/codeql-action/autobuild": 3,
    "github/codeql-action/init": 3,
}


def _prepend_to_path(directory: str) -> None:
    """Prepend *directory* to PATH if not already present (case-insensitive, entry-level check).

    Uses os.pathsep for splitting so this works correctly on all platforms
    (';' on Windows, ':' on POSIX).  The comparison is case-folded on Windows
    to avoid growing PATH indefinitely when the same directory appears with
    different capitalisation (e.g. 8.3 short name vs. long name).
    """
    sep = os.pathsep
    current_entries = os.environ.get("PATH", "").split(sep)
    if sys.platform == "win32":
        # Windows paths are case-insensitive
        already_present = any(e.casefold() == directory.casefold() for e in current_entries)
    else:
        already_present = directory in current_entries
    if not already_present:
        os.environ["PATH"] = f"{directory}{sep}{os.environ.get('PATH', '')}"


def _find_actionlint() -> str | None:
    found = shutil.which("actionlint")
    if found:
        return found
    if sys.platform == "win32":
        candidates: list[Path] = [
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Microsoft"
            / "WinGet"
            / "Links"
            / "actionlint.exe",
            Path(os.environ.get("USERPROFILE", "")) / "go" / "bin" / "actionlint.exe",
            Path(r"C:\Program Files\actionlint\actionlint.exe"),
            Path(r"C:\Go\bin\actionlint.exe"),
        ]
        winget_pkgs = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.is_dir():
            with contextlib.suppress(OSError):
                # Sort so that the lexicographically last (typically newest) version wins
                # when multiple versions are installed side-by-side via WinGet.
                candidates.extend(sorted(winget_pkgs.glob("**/actionlint.exe")))
        for candidate in candidates:
            if candidate.is_file():
                _prepend_to_path(str(candidate.parent))
                return str(candidate)
    return None


def _check_actionlint(results_dir: Path) -> StepResult:
    """Validate GitHub Actions workflow syntax with actionlint."""
    actionlint_bin = _find_actionlint()
    if not actionlint_bin:
        return StepResult(
            "GHA Actionlint",
            "SKIP",
            "Install: go install github.com/rhysd/actionlint/cmd/actionlint@latest",
        )
    workflows = list((ROOT / ".github/workflows").glob("*.yml"))
    if not workflows:
        return StepResult("GHA Actionlint", "SKIP", "No workflow files found")
    # Disable actionlint's auto-spawned shellcheck/pyflakes subprocesses: on some
    # Windows hosts they hang indefinitely (no upstream timeout) and freeze Phase 1.
    # Workflow syntax + action-reference validation still runs from actionlint itself.
    cmd = [
        actionlint_bin,
        "-shellcheck=",
        "-pyflakes=",
        "-format",
        "{{json .}}",
        *[str(w) for w in workflows],
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        out_file = results_dir / "actionlint.json"
        out_file.write_text("[]", encoding="utf-8")
        return StepResult(
            "GHA Actionlint",
            "FAIL",
            "actionlint did not return within 60s (likely environmental hang)",
        )
    out_file = results_dir / "actionlint.json"
    out_file.write_text(result.stdout or "[]", encoding="utf-8")
    if result.returncode != 0:
        try:
            errors = json.loads(result.stdout or "[]")
            return StepResult("GHA Actionlint", "FAIL", f"{len(errors)} workflow error(s)")
        except Exception:
            return StepResult("GHA Actionlint", "FAIL", result.stderr[:200])
    return StepResult("GHA Actionlint", "PASS", f"{len(workflows)} workflow(s) valid")


def _check_action_versions() -> StepResult:
    """Detect any GitHub Actions pinned below their known minimum major version.

    Recognises two pin styles:
      - SHA-pinned:  uses: owner/action@<40-hex-chars>  # v4
      - Tag-pinned:  uses: owner/action@v4
    All workflows in this repo use SHA pinning (best practice). The tag-pinned
    pattern is only checked for downgrade detection in case tag pins are ever
    introduced alongside SHA pins.
    """
    import re

    workflows_dir = ROOT / ".github/workflows"
    if not workflows_dir.exists():
        return StepResult("GHA Version Guard", "SKIP", "No .github/workflows/ directory")

    # Matches SHA-pinned actions: owner/repo@<40 hex chars>  (optional trailing comment)
    sha_pattern = re.compile(r"uses:\s+([\w/-]+)@([0-9a-f]{40})")
    # Matches tag-pinned actions: owner/repo@v3
    tag_pattern = re.compile(r"uses:\s+([\w/-]+)@v(\d+)")

    issues = []
    sha_total = 0
    tag_total = 0

    for wf_file in sorted(workflows_dir.glob("*.yml")):
        text = wf_file.read_text(encoding="utf-8")
        sha_total += len(sha_pattern.findall(text))
        for match in tag_pattern.finditer(text):
            tag_total += 1
            action, version_str = match.group(1), match.group(2)
            version = int(version_str)
            min_ver = _ACTION_MIN_VERSIONS.get(action)
            if min_ver and version < min_ver:
                issues.append(f"{wf_file.name}: {action}@v{version} (minimum: v{min_ver})")

    if issues:
        for issue in issues:
            print(f"  \u26a0  {issue}", flush=True)
        return StepResult(
            "GHA Version Guard", "FAIL", f"{len(issues)} downgraded action(s) detected"
        )

    total = sha_total + tag_total
    detail = f"{total} action pins verified ({sha_total} SHA-pinned, {tag_total} tag-pinned)"
    return StepResult("GHA Version Guard", "PASS", detail)


def _parse_zizmor_output(stdout: str, returncode: int, *, stderr: str = "") -> StepResult:
    """Parse zizmor JSON stdout. High/Critical → FAIL; tool/parse errors → FAIL.

    Locked provisioned zizmor is a hard gate: empty/unparseable output is never SKIP.
    Known finding exit codes are 13/14; any other nonzero exit is a tool error.
    """
    finding_exit_codes = {13, 14}
    err_tail = (stderr or "").strip()[-500:]

    def _tool_fail(reason: str) -> StepResult:
        detail = reason if not err_tail else f"{reason}: {err_tail}"
        return StepResult("GHA Zizmor (Security)", "FAIL", detail)

    if not stdout.strip():
        if returncode == 0:
            return StepResult("GHA Zizmor (Security)", "PASS", "0 finding(s), none high/critical")
        return _tool_fail(f"zizmor error (exit {returncode}) with empty stdout")
    try:
        data = json.loads(stdout)
        if not isinstance(data, list):
            return _tool_fail(f"unparseable zizmor output (exit {returncode}) — expected JSON list")
        high: list[object] = []
        malformed = 0
        for finding in data:
            if not isinstance(finding, dict):
                malformed += 1
                continue
            try:
                severity = str(finding.get("determinations", {}).get("severity", "")).lower()
            except Exception:
                malformed += 1
                continue
            if severity in ("high", "critical"):
                high.append(finding)
        if high:
            return StepResult(
                "GHA Zizmor (Security)", "FAIL", f"{len(high)} high/critical finding(s)"
            )
        if malformed:
            return _tool_fail("unparseable zizmor finding entry — expected objects")
        if returncode not in ({0} | finding_exit_codes):
            return _tool_fail(f"zizmor error (exit {returncode}) despite parseable output")
        return StepResult(
            "GHA Zizmor (Security)", "PASS", f"{len(data)} finding(s), none high/critical"
        )
    except Exception as exc:
        return _tool_fail(f"unparseable zizmor output (exit {returncode}): {exc}")


# Root uv project: locked Python CLIs for the root runner (not optional host PATH tools).
# Add future root CLIs: see docs/DEVELOPMENT.md ("Adding a root-locked CLI").
# Root `.venv` is owned by this sync — do not install ad-hoc packages into it.
_ROOT_VENV_NAME = ".venv"
_ROOT_UV_DEV_GROUP = "dev"
ROOT_REQUIRED_DEV_CLIS: tuple[str, ...] = ("zizmor",)
# Optional override when the console-script name differs from the package/tool id.
ROOT_CLI_EXECUTABLES: dict[str, str] = {}
ZIZMOR_PYPI_PACKAGE = "zizmor"
ZIZMOR_PRECOMMIT_GITHUB_REPO = "zizmorcore/zizmor-pre-commit"
_UV_ENV_OVERRIDE_KEYS = ("UV_FROZEN", "UV_NO_SYNC", "UV_OFFLINE")


def _root_venv_dir() -> Path:
    """Repo-root uv project environment (future: .venv_test if root gains a test/runtime split)."""
    return ROOT / _ROOT_VENV_NAME


def _root_cli_bin(venv: Path, tool: str) -> Path:
    """Return the platform path for a console-script installed into *venv*."""
    exe_name = ROOT_CLI_EXECUTABLES.get(tool, tool)
    binary = f"{exe_name}.exe" if sys.platform == "win32" else exe_name
    scripts = "Scripts" if sys.platform == "win32" else "bin"
    return venv / scripts / binary


def _zizmor_bin_in_venv(venv: Path) -> Path:
    return _root_cli_bin(venv, ZIZMOR_PYPI_PACKAGE)


def read_pyproject_dependency_pin(pyproject_text: str, package: str) -> str | None:
    """Return X.Y.Z from a quoted ``package==X.Y.Z`` line in pyproject text, or None."""
    pattern = re.compile(rf'(?m)^\s*"{re.escape(package)}==(\d+\.\d+\.\d+)"\s*,?\s*(?:#.*)?$')
    match = pattern.search(pyproject_text)
    return match.group(1) if match else None


def read_precommit_github_rev(precommit_text: str, github_repo: str) -> str | None:
    """Return X.Y.Z from ``repo: https://github.com/{github_repo}`` + ``rev: vX.Y.Z``."""
    pattern = re.compile(
        rf"(?m)^\s*-?\s*repo:\s*https://github\.com/{re.escape(github_repo)}\s*\r?\n"
        rf"\s*rev:\s*v(\d+\.\d+\.\d+)\s*(?:#.*)?$"
    )
    match = pattern.search(precommit_text)
    return match.group(1) if match else None


def _missing_root_clis(venv: Path, tools: tuple[str, ...] = ROOT_REQUIRED_DEV_CLIS) -> list[str]:
    return [tool for tool in tools if not _root_cli_bin(venv, tool).is_file()]


def _root_uv_sync_env(venv: Path) -> dict[str, str]:
    """Build env for root ``uv sync``: pin project env, drop conflicting UV_* overrides."""
    env = os.environ.copy()
    for key in _UV_ENV_OVERRIDE_KEYS:
        env.pop(key, None)
    env["UV_PROJECT_ENVIRONMENT"] = str(venv.resolve())
    return env


def _root_uv_sync_cmd(uv: str, *, check_only: bool = False) -> list[str]:
    cmd = [
        uv,
        "sync",
        "--locked",
        "--group",
        _ROOT_UV_DEV_GROUP,
        "--python",
        sys.executable,
    ]
    if check_only:
        cmd.append("--check")
    return cmd


def _uv_sync_detail(completed: subprocess.CompletedProcess[str]) -> str:
    return (completed.stderr or completed.stdout or "").strip()[-500:]


def _verify_root_venv_locked(venv: Path) -> None:
    """FAIL closed when SKIP_VENV_INSTALL=1 but root ``.venv`` drifts from ``uv.lock``."""
    uv = ensure_uv(ROOT)
    completed = subprocess.run(  # noqa: S603
        _root_uv_sync_cmd(uv, check_only=True),
        cwd=str(ROOT),
        env=_root_uv_sync_env(venv),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=ROOT_VENV_SYNC_TIMEOUT,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "SKIP_VENV_INSTALL=1 but root "
            f"{_ROOT_VENV_NAME} is out of sync with uv.lock "
            f"(exit {completed.returncode}): {_uv_sync_detail(completed)}"
        )


def _ensure_root_venv() -> Path:
    """Sync root ``uv.lock`` into ``ROOT/.venv`` (required for root-locked CLIs).

    Raises RuntimeError when sync fails or SKIP_VENV_INSTALL=1 and the env is
    incomplete / out of lockstep. Does not consult the global PATH.
    """
    venv = _root_venv_dir()
    if os.getenv("SKIP_VENV_INSTALL") == "1":
        missing = _missing_root_clis(venv)
        if missing:
            raise RuntimeError(
                "SKIP_VENV_INSTALL=1 but root "
                f"{_ROOT_VENV_NAME} is missing required CLI(s): {', '.join(missing)} — "
                "re-run without SKIP_VENV_INSTALL so uv can sync from uv.lock"
            )
        _verify_root_venv_locked(venv)
        return venv
    uv = ensure_uv(ROOT)
    cmd = _root_uv_sync_cmd(uv)
    log.info("Synchronizing root %s with uv (group=%s)...", _ROOT_VENV_NAME, _ROOT_UV_DEV_GROUP)
    try:
        completed = subprocess.run(  # noqa: S603
            cmd,
            cwd=str(ROOT),
            env=_root_uv_sync_env(venv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=ROOT_VENV_SYNC_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"uv sync --locked timed out after {ROOT_VENV_SYNC_TIMEOUT}s for root {_ROOT_VENV_NAME}"
        ) from exc
    if completed.returncode != 0:
        raise RuntimeError(
            f"uv sync --locked --group {_ROOT_UV_DEV_GROUP} failed for root "
            f"{_ROOT_VENV_NAME} (exit {completed.returncode}): {_uv_sync_detail(completed)}"
        )
    missing = _missing_root_clis(venv)
    if missing:
        raise RuntimeError(
            f"required root CLI(s) missing after uv sync in {venv}: {', '.join(missing)}"
        )
    return venv


def _check_zizmor(results_dir: Path) -> StepResult:
    """Security audit GitHub Actions workflows with locked root zizmor (FAIL if unprovisioned)."""
    try:
        venv = _ensure_root_venv()
        zizmor_bin = str(_zizmor_bin_in_venv(venv))
        workflows_dir = ROOT / ".github/workflows"
        result = subprocess.run(  # noqa: S603
            [zizmor_bin, "--format", "json", "--offline", "--no-progress", str(workflows_dir)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=ZIZMOR_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return StepResult(
            "GHA Zizmor (Security)",
            "FAIL",
            f"zizmor timed out after {ZIZMOR_TIMEOUT}s",
        )
    except (RuntimeError, OSError) as exc:
        return StepResult("GHA Zizmor (Security)", "FAIL", str(exc))
    (results_dir / "zizmor.json").write_text(result.stdout or "", encoding="utf-8")
    if result.stderr:
        (results_dir / "zizmor.stderr.txt").write_text(result.stderr, encoding="utf-8")
    return _parse_zizmor_output(result.stdout or "", result.returncode, stderr=result.stderr or "")


def _check_optional_import_typing() -> StepResult:
    """Keep optional imports mypy-clean when packages are installed without stubs."""
    issues: list[str] = []
    for path in _OPTIONAL_IMPORT_GUARD_PATHS:
        if not path.exists():
            issues.append(f"{path}: missing")
            continue
        try:
            rel = path.relative_to(REPO_ROOT)
        except ValueError:
            rel = path
        forward_annotations: dict[str, int] = {}
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            annotation_match = re.fullmatch(r"([A-Za-z_]\w*)\s*:\s*Any(?:\s*#.*)?", stripped)
            if annotation_match:
                forward_annotations[annotation_match.group(1)] = lineno

            has_requests_import = stripped.startswith("import requests")
            has_type_ignore = "type: ignore[import-untyped]" in line
            if has_requests_import and not has_type_ignore:
                issues.append(f"{rel}:{lineno} import requests lacks type ignore")

            import_match = re.fullmatch(
                r"import\s+([A-Za-z_]\w*)(?:\s+as\s+([A-Za-z_]\w*))?(?:\s*#.*)?",
                stripped,
            )
            if import_match:
                bound_name = import_match.group(2) or import_match.group(1)
                annotated_at = forward_annotations.get(bound_name)
                if annotated_at is not None:
                    issues.append(
                        f"{rel}:{lineno} import redefines {bound_name!r} "
                        f"annotated at line {annotated_at}"
                    )

    if issues:
        for issue in issues:
            print(f"  optional import typing issue: {issue}", flush=True)
        return StepResult(
            "Optional Import Typing Guard",
            "FAIL",
            f"{len(issues)} optional import typing issue(s)",
        )
    return StepResult(
        "Optional Import Typing Guard",
        "PASS",
        f"{len(_OPTIONAL_IMPORT_GUARD_PATHS)} file(s) verified",
    )


def _check_runner_requests_import_typing() -> StepResult:
    """Backward-compatible wrapper for the old guard name used by older tests/hooks."""
    return _check_optional_import_typing()


def _print_step_result(r: StepResult) -> None:
    """Print a single GHA check result in the [ROOT] format."""
    _STATUS_COLOUR = {
        "PASS": "\033[92m",
        "FAIL": "\033[91m",
        "WARN": "\033[93m",
        "SKIP": "\033[93m",
    }
    fill_width = 46
    dots = "." * max(1, fill_width - len(r.name))
    colour = _STATUS_COLOUR.get(r.status, "")
    status_str = _c(colour, r.status)
    detail = f" ({r.detail})" if r.detail else ""
    sys.stdout.write(f"[ROOT] {r.name} {dots} {status_str}{detail}\n")
    sys.stdout.flush()


def _run_gha_checks() -> list[SuiteResult]:
    """Run all GHA validation checks and return SuiteResult list for the summary."""
    results_dir = ROOT / "test-results"
    shutil.rmtree(results_dir, ignore_errors=True)
    results_dir.mkdir(exist_ok=True)

    step_results = [
        _check_optional_import_typing(),
        _check_actionlint(results_dir),
        _check_action_versions(),
        _check_zizmor(results_dir),
    ]

    suite_results: list[SuiteResult] = []
    for sr in step_results:
        _print_step_result(sr)
        ok = sr.status in ("PASS", "WARN")
        skipped = sr.status == "SKIP"
        suite_results.append(
            SuiteResult(
                name=sr.name,
                ok=ok,
                skipped=skipped,
                required=not skipped,
                notes=[sr.detail] if sr.detail else [],
            )
        )
    return suite_results


# ---------------------------------------------------------------------------
# Phase 1 suites -- unit / static (run in parallel, no server)
# ---------------------------------------------------------------------------


def _suite_csharp_unit() -> SuiteResult:
    """C# Client -- Phase 1 (static + unit).  Delegates to sub-project runner.

    Covers: dotnet format, NuGet vulnerability scan, build, unit tests.
    """
    return _delegate_to_runner(
        name="csharp-client-static",
        runner_dir=CSHARP_DIR,
        phase_args=["--phase1"],
        label="csharp runner (phase1)",
    )


def _suite_console_unit() -> SuiteResult:
    """Console Client -- Phase 1 (static + unit).  Delegates to sub-project runner.

    Covers: ruff, mypy, bandit, pytest unit tests.
    """
    return _delegate_to_runner(
        name="console-client-static",
        runner_dir=CONSOLE_DIR,
        phase_args=["--phase1"],
        label="console runner (phase1)",
    )


def _suite_webclient_python_unit() -> SuiteResult:
    """Web Client -- Python Phase 1 (static + unit).  Delegates to sub-project runner.

    Covers: ruff, mypy, bandit, pip-audit, pytest unit tests.
    """
    return _delegate_to_runner(
        name="web-client-static-python",
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--phase1-python"],
        label="webclient runner (phase1-python)",
        extra_env={
            "IJT_WEB_TEST_RESULTS_DIR": str(WEB_CLIENT_RESULTS_DIR / "phase1-python"),
        },
    )


def _suite_webclient_js_unit() -> SuiteResult:
    """Web Client -- JavaScript Phase 1 (static + unit).  Delegates to sub-project runner.

    Covers: ESLint, stylelint, npm audit, vitest unit tests.
    """
    return _delegate_to_runner(
        name="web-client-static-js",
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--phase1-js", "--skip-performance"],
        label="webclient runner (phase1-js)",
        extra_env={
            **_vitest_nested_env(),
            "IJT_WEB_TEST_RESULTS_DIR": str(WEB_CLIENT_RESULTS_DIR / "phase1-js"),
        },
    )


def _suite_webclient_performance() -> SuiteResult:
    """Run Web Client timing budgets after parallel Phase 1 workers have exited."""
    return _delegate_to_runner(
        name="web-client-performance",
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--performance-only"],
        label="webclient runner (isolated performance)",
        extra_env={
            "IJT_WEB_TEST_RESULTS_DIR": str(WEB_CLIENT_RESULTS_DIR / "performance"),
        },
    )


def _suite_testclient_phase1() -> SuiteResult:
    """Test Client -- Phase 1 (static + full collection).  Delegates to sub-project runner.

    Covers: ruff, mypy, bandit, pytest tests/unit/ (real unit test run).
    """
    return _delegate_to_runner(
        name="test-client-static",
        runner_dir=TEST_CLIENT_DIR,
        phase_args=["--phase1"],
        label="testclient runner (phase1)",
        timeout=_int_env("IJT_SUITE_TIMEOUT", 900),
    )


def _suite_performance_unit() -> SuiteResult:
    """Performance Client -- Phase 1 (static + unit).  Delegates to sub-project runner.

    Covers: ruff, mypy, bandit, pytest unit tests with coverage.
    """
    return _delegate_to_runner(
        name="performance-client-static",
        runner_dir=PERFORMANCE_DIR,
        phase_args=["--phase1"],
        label="performance runner (phase1)",
    )


def _suite_node_unit() -> SuiteResult:
    """Node Client -- Phase 1 (static + unit).  Delegates to sub-project runner.

    Covers: npm ci, ESLint, npm audit, vitest unit tests.
    """
    return _delegate_to_runner(
        name="node-client-static",
        runner_dir=NODE_CLIENT_DIR,
        phase_args=["--phase1"],
        label="node runner (phase1)",
        extra_env=_vitest_nested_env(),
    )


def _suite_server_static() -> SuiteResult:
    """Server -- Phase 1 (static).  Delegates to server sub-project runner.

    Covers: hadolint (Dockerfile lint), yamllint, any server-side static checks.
    """
    return _delegate_to_runner(
        name="server-static",
        runner_dir=SERVER_DIR,
        phase_args=["--phase1"],
        label="server runner (phase1)",
    )


# ---------------------------------------------------------------------------
# Git-sanity suite -- verify no source file is accidentally gitignored
# ---------------------------------------------------------------------------

# Extensions that identify source files (not build artefacts or data files).
_SOURCE_EXTS: frozenset[str] = frozenset(
    {
        ".py",
        ".mjs",
        ".js",
        ".ts",
        ".cs",
        ".csproj",
        ".sln",
    }
)

# Exact directory names that are always build artefacts or runtime caches.
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        "__pycache__",
        "bin",
        "obj",
        "build",
        ".git",
        ".state",
        "pki",
        "PKI",
        ".ruff_cache",
        ".mypy_cache",
        "dist",
        ".pytest_cache",
        "tmp",
        "fixtures",
        "test-results",
    }
)


def _skip_dir(name: str) -> bool:
    """Return True if *name* is a build-artefact or runtime-cache directory.

    Handles exact names (node_modules) and common prefix patterns (.venv*,
    venv*, *.egg-info) without requiring an exhaustive list of every local
    variant.
    """
    if name in _SKIP_DIRS:
        return True
    # Canonical virtual-environment dirs (.venv*, .venv_test*) and legacy forms
    # (venv*, .venv_wsl etc.) are both skipped so machines mid-transition are
    # handled safely before cleanup fires.
    if name.startswith(".venv") or name.startswith("venv"):
        return True
    # Python packaging artefacts
    return name.endswith(".egg-info") or name.endswith(".dist-info")


def _collect_source_files(base: Path) -> list[str]:
    """Return all source file paths under *base* relative to REPO_ROOT.

    Uses os.walk with in-place directory pruning so build artefacts, venvs,
    and caches are never descended into.
    """
    files: list[str] = []
    for root, dirs, filenames in os.walk(base):
        # Prune in place — os.walk will not descend into pruned directories.
        dirs[:] = [d for d in dirs if not _skip_dir(d)]
        root_path = Path(root)
        for fname in filenames:
            if Path(fname).suffix in _SOURCE_EXTS:
                rel = (root_path / fname).relative_to(REPO_ROOT)
                files.append(str(rel).replace("\\", "/"))
    return files


def _suite_gitignore_sanity() -> SuiteResult:
    """Verify that no on-disk source file is accidentally matched by a .gitignore rule.

    Uses ``git check-ignore --stdin --no-index`` which evaluates .gitignore
    patterns against file *paths* without requiring the files to be tracked.

    SCOPE — what this check catches and what it does not:

    ✔  A file exists in the developer's working tree but is matched by a
       .gitignore rule (class of bug in commit 9598856).  On the developer
       machine the file is present so os.walk finds it; check-ignore then
       flags the offending pattern before the developer can commit.

    ✘  A file that was accidentally gitignored and *never committed* will not
       exist on a fresh CI checkout, so os.walk will not find it and this
       check cannot flag it in CI.

    The complementary CI-level guard is the Playwright smoke test suite: if
    a JS/CSS module is missing the browser will fail to load the page, causing
    the smoke tests to fail.  Together the two layers cover both local and CI
    scenarios.
    """
    name = "repo-static-gitignore-check"
    t0 = time.monotonic()

    source_files = _collect_source_files(REPO_ROOT / "OPC_UA_Clients")
    source_files += _collect_source_files(REPO_ROOT / "OPC_UA_Servers")

    if not source_files:
        return SuiteResult(name, True, notes=["no source files found to check"])

    try:
        proc = subprocess.run(
            ["git", "check-ignore", "--stdin", "--no-index", "-v"],
            input="\n".join(source_files),
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            timeout=30,
        )
    except FileNotFoundError:
        return SuiteResult(name, True, skipped=True, notes=["git not in PATH"])
    except subprocess.TimeoutExpired:
        return SuiteResult(name, False, time.monotonic() - t0, notes=["git check-ignore timed out"])

    # git check-ignore writes to stdout the paths it matched; any output = failure.
    ignored = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]

    if ignored:
        lines = [
            f"Scanned {len(source_files)} source files.\n",
            "ERROR: the following source files are matched by .gitignore rules.",
            "They will be MISSING on every fresh git clone:\n",
        ]
        lines.extend(f"  {entry}" for entry in ignored)
        lines.append(
            "\nFix: remove or narrow the offending .gitignore pattern, then run: git add <file>"
        )
        return SuiteResult(name, False, time.monotonic() - t0, output="\n".join(lines))

    notes = [f"{len(source_files)} source files checked — none gitignored"]
    return SuiteResult(name, True, time.monotonic() - t0, notes=notes)


# ---------------------------------------------------------------------------
# Phase 1 suite -- markdown hygiene (no private paths or internal references)
# ---------------------------------------------------------------------------

# Patterns that must never appear in committed .md files.
# Key = string to search for, Value = human-readable reason.
_MD_PRIVATE_PATTERNS: dict[str, str] = {
    "C:\\\\": "Windows absolute path",
    "C:/DDrive": "machine-specific path",
    "C:/Users": "Windows user absolute path",
    "MyWork": "private repository reference",
    "".join(("Cod", "ex", "Sandbox", "Offline")): "sandbox user marker",
    "Access Rules (CRITICAL)": "AI assistant permission block",
    "Never Violate": "AI assistant instruction language",
    "user reviews and commits manually": "personal workflow rule",
    "user explicitly requests": "personal workflow rule",
}


def _suite_md_hygiene() -> SuiteResult:
    """Scan all committed .md files for private paths and internal references.

    Catches content that belongs in private context files (e.g. absolute local
    paths, internal repo names, personal workflow rules) before it reaches the
    public repo.
    """
    name = "repo-static-markdown-leak-check"
    t0 = time.monotonic()

    md_files = sorted(REPO_ROOT.rglob("*.md"))
    # Exclude generated output directories and gitignored output files
    _EXCLUDED_MD_PARTS = {"node_modules", "test-results", ".git"}
    _EXCLUDED_MD_NAMES = {"TestOutput.md"}
    md_files = [
        f
        for f in md_files
        if not any(part in f.parts for part in _EXCLUDED_MD_PARTS)
        and f.name not in _EXCLUDED_MD_NAMES
    ]

    violations: list[str] = []
    for md_file in md_files:
        try:
            content = md_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = md_file.relative_to(REPO_ROOT)
        for pattern, reason in _MD_PRIVATE_PATTERNS.items():
            if pattern in content:
                # Find line numbers
                for lineno, line in enumerate(content.splitlines(), 1):
                    if pattern in line:
                        violations.append(f"  {rel}:{lineno} — {reason}: {line.strip()[:120]}")

    if violations:
        lines = [
            f"Scanned {len(md_files)} markdown files.\n",
            "ERROR: the following .md files contain private or internal content:\n",
        ]
        lines.extend(violations)
        lines.append(
            "\nFix: move internal content to private context files; public .md files must be"
            " free of local paths, internal repo names, and personal workflow rules."
        )
        return SuiteResult(name, False, time.monotonic() - t0, output="\n".join(lines))

    notes = [f"{len(md_files)} markdown files checked — no private content found"]
    return SuiteResult(name, True, time.monotonic() - t0, notes=notes)


def _suite_root_python_tests() -> SuiteResult:
    """Run all repo-root Python tests under ``tests/`` with strict JUnit verification."""
    name = "repo-static-root-tests"
    t0 = time.monotonic()
    tests_dir = REPO_ROOT / "tests"
    if not tests_dir.is_dir():
        return SuiteResult(
            name,
            True,
            time.monotonic() - t0,
            incomplete=True,
            notes=[f"root tests directory missing: {tests_dir}"],
        )

    prep_outputs: list[str] = []
    import importlib.metadata
    import importlib.util

    def _root_asyncua_needs_sync() -> bool:
        if importlib.util.find_spec("asyncua") is None:
            return True
        req_file = REPO_ROOT / "OPC_UA_Servers" / "Release2" / "tests" / "requirements.txt"
        if not req_file.is_file():
            return False
        for raw_line in req_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line.lower().startswith("asyncua=="):
                expected_ver = line.split("==", 1)[1].strip()
                try:
                    return importlib.metadata.version("asyncua") != expected_ver
                except importlib.metadata.PackageNotFoundError:
                    return True
        return False

    if _root_asyncua_needs_sync() and not _ensure_server_smoke_requirements(
        sys.executable, prep_outputs, "Root Python Tests"
    ):
        return SuiteResult(
            name,
            False,
            time.monotonic() - t0,
            output="".join(prep_outputs),
            notes=["failed to install asyncua requirements for root tests"],
        )

    results_dir = ROOT / "test-results" / "root-tests"
    results_dir.mkdir(parents=True, exist_ok=True)
    junit_path = results_dir / "pytest.xml"
    with contextlib.suppress(OSError):
        junit_path.unlink(missing_ok=True)

    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "IJT_PRIVATE_MODULES",
            "IJT_ROOT_PARALLEL_TARGETS",
            "IJT_WEB_TEST_RESULTS_DIR",
            "IJT_CHILD_RESULT_FILE",
            "IJT_CHILD_RUN_TOKEN",
        }
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    with tempfile.TemporaryDirectory(prefix="ijt_root_tests_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            "tests/",
            "-q",
            "--tb=short",
            f"--junitxml={junit_path}",
            "-o",
            f"cache_dir={tmp_path / 'pytest-cache'}",
            f"--basetemp={tmp_path / 'basetemp'}",
        ]
        rc, out = _run_captured(
            cmd,
            cwd=REPO_ROOT,
            label="Root Python Tests",
            env=env,
            timeout=SUITE_TIMEOUT,
        )

    dt = time.monotonic() - t0
    if rc == -1:
        return SuiteResult(name, False, dt, output=out, notes=["timed out"])

    if rc != 0:
        counts_str = ""
        notes: list[str] = [f"pytest tests/ exited {rc}"]
        try:
            parsed = parse_and_validate_junit_xml(junit_path)
            parts: list[str] = []
            if parsed.failures:
                parts.append(f"{parsed.failures} failed")
            if parsed.errors:
                parts.append(f"{parsed.errors} errors")
            if parsed.passed:
                parts.append(f"{parsed.passed} passed")
            if parsed.skipped:
                parts.append(f"{parsed.skipped} skipped")
            counts_str = ", ".join(parts)
        except ValueError as exc:
            notes.append(str(exc))
        return SuiteResult(name, False, dt, output=out, counts=counts_str, notes=notes)

    try:
        verified = verify_junit_report(junit_path, label="Repo - Root Python Tests")
    except ValueError as exc:
        return SuiteResult(
            name,
            True,
            dt,
            incomplete=True,
            output=out,
            notes=[str(exc)],
        )

    counts_parts = [f"{verified.passed} passed"]
    if verified.skipped:
        counts_parts.append(f"{verified.skipped} skipped")
    return SuiteResult(name, True, dt, output=out, counts=", ".join(counts_parts))


# ---------------------------------------------------------------------------
# Phase 2 suites -- live / integration (run in parallel, each owns its server)
# ---------------------------------------------------------------------------


def _ensure_server_smoke_requirements(python: str, outputs: list[str], label: str) -> bool:
    """Install smoke-test requirements once across parallel server smoke suites."""
    global _server_smoke_requirements_ready
    smoke_reqs = SERVER_DIR / "tests" / "requirements.txt"
    if not smoke_reqs.exists():
        return True
    with _SERVER_SMOKE_REQUIREMENTS_LOCK:
        if _server_smoke_requirements_ready:
            return True
        rc_pip, out = _run_captured(
            [
                python,
                "-m",
                "pip",
                "install",
                "-q",
                "--disable-pip-version-check",
                *_pip_constraint_args(),
                "-r",
                str(smoke_reqs),
            ],
            cwd=SERVER_DIR,
            label=label,
        )
        outputs.append(out)
        _server_smoke_requirements_ready = rc_pip == 0
        return _server_smoke_requirements_ready


def _suite_server_smoke() -> SuiteResult:
    """OPC UA server smoke test (TCP connection + basic node browse).

    Starts a server on the native port (OPCUA_PORT / 40451), runs smoke_test.py,
    then stops the server.  Uses the same _start_server / _stop_server helpers
    that previously backed the full Phase 2 shared server.

    Skips gracefully if neither native binary nor Docker is available.
    """
    name = "server-smoke"
    t0 = time.monotonic()

    if not SMOKE_TEST.exists():
        return SuiteResult(name, True, skipped=True, notes=["smoke_test.py not found"])

    python = _current_python()
    outputs: list[str] = []
    started_server = False

    try:
        server_start_result = _start_server()

        # None means Docker not available and native binary failed
        if server_start_result is None:
            return SuiteResult(
                name,
                True,
                time.monotonic() - t0,
                skipped=True,
                notes=["Native OPC UA binary and Docker not available; skipping server smoke test"],
            )

        started_server = server_start_result

        if not _ensure_server_smoke_requirements(python, outputs, "pip install (smoke)"):
            return SuiteResult(
                name,
                False,
                time.monotonic() - t0,
                output="\n".join(outputs),
                notes=["pip install failed"],
            )

        rc, out = _run_captured(
            [python, str(SMOKE_TEST), "--tcp-timeout", "30"],
            cwd=SERVER_DIR,
            label="smoke_test.py --tcp-timeout 30",
        )
        outputs.append(out)
        output = "\n".join(outputs)
        return SuiteResult(
            name,
            rc == 0,
            time.monotonic() - t0,
            output=output,
            counts=_parse_suite_counts(output),
        )
    finally:
        if started_server:
            _stop_server()


def _suite_server_linux_package_smoke() -> SuiteResult:
    """Build the Docker image from the Linux ZIP package and smoke-test it."""
    name = "server-linux-package-smoke"
    t0 = time.monotonic()
    outputs: list[str] = []
    notes: list[str] = []

    docker = _find_cmd(["docker", "docker.exe"])
    if not docker:
        return SuiteResult(name, True, skipped=True, notes=["docker not in PATH"])

    image = "opcua-ijt-server:linux-package-smoke"
    container = "opcua_ijt_server_linux_package_smoke"
    port = OPCUA_SERVER_PORT_SERVER_DOCKER
    endpoint = f"opc.tcp://localhost:{port}"

    try:
        with _docker_cli_exclusive():
            _DOCKER_PROBE_DIAG.daemon = None
            if not _docker_daemon_running(docker):
                diag = getattr(_DOCKER_PROBE_DIAG, "daemon", None)
                note = (
                    f"Docker daemon not running ({diag})" if diag else "Docker daemon not running"
                )
                return SuiteResult(name, True, skipped=True, notes=[note])
            linux_skip = _docker_linux_engine_skip_note(docker)
            if linux_skip:
                return SuiteResult(name, True, skipped=True, notes=[linux_skip])
            if not _LINUX_PACKAGE_ZIP.exists():
                return SuiteResult(
                    name,
                    False,
                    time.monotonic() - t0,
                    notes=[f"missing package: {_LINUX_PACKAGE_ZIP.name}"],
                )
            if not SMOKE_TEST.exists():
                return SuiteResult(name, True, skipped=True, notes=["smoke_test.py not found"])
            return _server_linux_package_smoke_under_lock(
                name=name,
                t0=t0,
                docker=docker,
                image=image,
                container=container,
                port=port,
                endpoint=endpoint,
                outputs=outputs,
                notes=notes,
            )
    except RuntimeError as exc:
        notes.append(f"docker CLI lock unavailable: {exc}")
        return SuiteResult(
            name,
            False,
            time.monotonic() - t0,
            output="\n".join(outputs),
            notes=notes,
        )


def _server_linux_package_smoke_under_lock(
    *,
    name: str,
    t0: float,
    docker: str,
    image: str,
    container: str,
    port: int,
    endpoint: str,
    outputs: list[str],
    notes: list[str],
) -> SuiteResult:
    """Docker build/run/smoke while holding the shared Docker CLI lock."""
    subprocess.run(
        [docker, "rm", "-f", container],
        cwd=str(SERVER_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    ok = False
    try:
        rc_build, out = _run_captured(
            [docker, "build", "-t", image, "."],
            cwd=SERVER_DIR,
            label="docker build (Linux package smoke)",
            timeout=DOCKER_BUILD_TIMEOUT,
        )
        outputs.append(out)
        if rc_build != 0:
            notes.append("docker build failed")
            return SuiteResult(
                name,
                False,
                time.monotonic() - t0,
                output="\n".join(outputs),
                notes=notes,
            )

        rc_run, out = _run_captured(
            [
                docker,
                "run",
                "-d",
                "--rm",
                "--name",
                container,
                "-p",
                f"{port}:{port}",
                "-e",
                f"OPCUA_SERVER_PORT={port}",
                "-e",
                "OPCUA_HOSTNAME=localhost",
                image,
            ],
            cwd=SERVER_DIR,
            label="docker run (Linux package smoke)",
            timeout=120,
        )
        outputs.append(out)
        if rc_run != 0:
            notes.append("docker run failed")
            return SuiteResult(
                name,
                False,
                time.monotonic() - t0,
                output="\n".join(outputs),
                notes=notes,
            )

        if not _wait_for_port(port, timeout=90):
            rc_logs, out = _run_captured(
                [docker, "logs", container],
                cwd=SERVER_DIR,
                label="docker logs (Linux package smoke)",
                timeout=60,
            )
            outputs.append(out)
            notes.append(f"server did not open port {port}; docker logs exit={rc_logs}")
            return SuiteResult(
                name,
                False,
                time.monotonic() - t0,
                output="\n".join(outputs),
                notes=notes,
            )

        python = _current_python()
        if not _ensure_server_smoke_requirements(
            python,
            outputs,
            "pip install (Linux package smoke)",
        ):
            notes.append("pip install failed")
            return SuiteResult(
                name,
                False,
                time.monotonic() - t0,
                output="\n".join(outputs),
                notes=notes,
            )

        rc_smoke, out = _run_captured(
            [python, str(SMOKE_TEST), "--endpoint", endpoint, "--tcp-timeout", "30"],
            cwd=SERVER_DIR,
            label="smoke_test.py (Linux package Docker)",
        )
        outputs.append(out)
        ok = rc_smoke == 0
        if not ok:
            notes.append("smoke test failed")
            rc_logs, out = _run_captured(
                [docker, "logs", container],
                cwd=SERVER_DIR,
                label="docker logs (Linux package smoke)",
                timeout=60,
            )
            outputs.append(out)
            notes.append(f"docker logs exit={rc_logs}")
    finally:
        rc_rm, out = _run_captured(
            [docker, "rm", "-f", container],
            cwd=SERVER_DIR,
            label="docker cleanup (Linux package smoke)",
            timeout=60,
        )
        outputs.append(out)
        if rc_rm != 0:
            notes.append("docker cleanup failed")
            ok = False

    output = "\n".join(outputs)
    return SuiteResult(
        name,
        ok,
        time.monotonic() - t0,
        output=output,
        notes=notes,
        counts=_parse_suite_counts(output),
    )


def _suite_csharp_live() -> SuiteResult:
    """C# Client -- Phase 2 (live).  Delegates to sub-project runner.

    Passes OPCUA_SERVER_PORT only (not OPCUA_SERVER_URL) so the C# runner's
    Phase 2 logic enters the fixture-managed path: OpcUaServerFixture.cs
    copies the binary, patches the port to 40464, and manages its own server
    instance.  Passing OPCUA_SERVER_URL would trigger the "user-managed server"
    branch which skips live tests when 40464 isn't already reachable.
    """
    return _delegate_to_runner(
        name="csharp-client-live",
        runner_dir=CSHARP_DIR,
        phase_args=["--phase2"],
        label="csharp runner (phase2)",
        extra_env={
            "OPCUA_SERVER_PORT": str(OPCUA_SERVER_PORT_CSHARP_CLIENT),
        },
    )


def _suite_console_live() -> SuiteResult:
    """Console Client -- Phase 2 (live).  Delegates to sub-project runner.

    No OPCUA_SERVER_URL passed — the Console runner owns its server on port 40461.
    """
    return _delegate_to_runner(
        name="console-client-live",
        runner_dir=CONSOLE_DIR,
        phase_args=["--phase2"],
        label="console runner (phase2)",
    )


def _opcua_security_env(*, target: str, sut: str, port: int) -> dict[str, str]:
    endpoint = f"opc.tcp://localhost:{port}"
    env = {
        "IJT_OPCUA_SECURITY_TARGET": target,
        "IJT_OPCUA_SECURITY_SUT": sut,
        "OPCUA_SERVER_PORT": str(port),
        "OPCUA_SERVER_URL": endpoint,
    }
    if sut == "linux":
        # Let Docker Compose build only when the image is missing. Forcing
        # --build here reintroduces the rebuild cost removed from CI.
        env["IJT_DOCKER_COMPOSE_BUILD"] = "0"
    return env


def _suite_csharp_opcua_security(*, target: str, sut: str, port: int) -> SuiteResult:
    env = _opcua_security_env(target=target, sut=sut, port=port)
    env["IJT_SERVER_URL"] = env["OPCUA_SERVER_URL"]
    return _delegate_to_runner(
        name=target,
        runner_dir=CSHARP_DIR,
        phase_args=[
            "--opcua-security",
            "--opcua-security-target",
            target,
            "--opcua-security-sut",
            sut,
            "--junit-xml",
            f"test-results/opcua-security-{target}.xml",
        ],
        label=f"csharp runner (OPC UA security {target})",
        extra_env=env,
        timeout=1200,
    )


def _suite_csharp_opcua_security_windows() -> SuiteResult:
    return _suite_csharp_opcua_security(
        target="csharp-client-opcua-security-windows",
        sut="windows",
        port=OPCUA_SERVER_PORT_CSHARP_OPCUA_SECURITY_WINDOWS,
    )


def _suite_csharp_opcua_security_linux() -> SuiteResult:
    return _suite_csharp_opcua_security(
        target="csharp-client-opcua-security-linux",
        sut="linux",
        port=OPCUA_SERVER_PORT_CSHARP_OPCUA_SECURITY_LINUX,
    )


def _suite_console_opcua_security(*, target: str, sut: str, port: int) -> SuiteResult:
    return _delegate_to_runner(
        name=target,
        runner_dir=CONSOLE_DIR,
        phase_args=[
            "--opcua-security",
            "--opcua-security-target",
            target,
            "--opcua-security-sut",
            sut,
        ],
        label=f"console runner (OPC UA security {target})",
        extra_env=_opcua_security_env(target=target, sut=sut, port=port),
        timeout=1200,
    )


def _suite_console_opcua_security_windows() -> SuiteResult:
    return _suite_console_opcua_security(
        target="console-client-opcua-security-windows",
        sut="windows",
        port=OPCUA_SERVER_PORT_CONSOLE_OPCUA_SECURITY_WINDOWS,
    )


def _suite_console_opcua_security_linux() -> SuiteResult:
    return _suite_console_opcua_security(
        target="console-client-opcua-security-linux",
        sut="linux",
        port=OPCUA_SERVER_PORT_CONSOLE_OPCUA_SECURITY_LINUX,
    )


def _suite_testclient_full() -> SuiteResult:
    """Test Client -- Phase 2 (live specification tests).  Delegates to sub-project runner.

    No OPCUA_SERVER_URL passed — the TestClient runner owns its server on port 40462.
    Uses 1200s timeout — specification tests span many OPC UA round-trips.
    """
    return _delegate_to_runner(
        name="test-client-live-specification-tests",
        runner_dir=TEST_CLIENT_DIR,
        phase_args=["--phase2"],
        label="testclient runner (phase2)",
        timeout=1200,
    )


def _suite_performance_live() -> SuiteResult:
    """Performance Client -- Phase 2 (live benchmark).  Delegates to sub-project runner.

    Runs live throughput & latency benchmark against standalone OPC UA mock server on port 40485.
    """
    return _delegate_to_runner(
        name="performance-client-live",
        runner_dir=PERFORMANCE_DIR,
        phase_args=["--phase2"],
        label="performance runner (phase2)",
        extra_env={
            "OPCUA_SERVER_PORT": str(OPCUA_SERVER_PORT_PERFORMANCE_CLIENT),
            "OPCUA_SERVER_URL": f"opc.tcp://localhost:{OPCUA_SERVER_PORT_PERFORMANCE_CLIENT}",
        },
        timeout=300,
    )


def _webclient_live_env(
    *,
    suite_name: str,
    opcua_port: int,
    ws_port: int | None = None,
    ui_port: int | None = None,
    feature_workers: int | None = None,
) -> dict[str, str]:
    """Environment for one isolated Web Client live suite.

    Pass OPCUA_SERVER_PORT, not OPCUA_TEST_ENDPOINT, so the Web Client runner
    owns server startup and then exports the endpoint to child test processes.
    """
    env = {
        "OPCUA_SERVER_PORT": str(opcua_port),
        "IJT_WEB_TEST_RESULTS_DIR": str(WEB_CLIENT_RESULTS_DIR / suite_name),
    }
    if ws_port is not None:
        env["WS_TEST_URL"] = f"ws://localhost:{ws_port}"
    if ui_port is not None:
        env["UI_TEST_PORT"] = str(ui_port)
        env["UI_TEST_BASE_URL"] = f"http://127.0.0.1:{ui_port}"
    if feature_workers is not None:
        env["IJT_PLAYWRIGHT_FEATURE_WORKERS"] = str(feature_workers)
    return env


def _suite_webclient_live_python_opcua() -> SuiteResult:
    """Web Client direct OPC UA and method tests with an owned simulator."""
    return _delegate_to_runner(
        name="web-client-live-opcua-direct",
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--python-opcua-only"],
        label="webclient runner (python-opcua)",
        extra_env=_webclient_live_env(
            suite_name="python-opcua",
            opcua_port=OPCUA_SERVER_PORT_WEB_CLIENT,
        ),
    )


def _suite_webclient_live_python_backend() -> SuiteResult:
    """Web Client Python WebSocket backend contract tests with owned services."""
    return _delegate_to_runner(
        name="web-client-live-websocket-api",
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--python-backend-only"],
        label="webclient runner (python-backend)",
        extra_env=_webclient_live_env(
            suite_name="python-backend",
            opcua_port=OPCUA_SERVER_PORT_WEB_CLIENT_BACKEND,
            ws_port=WEB_CLIENT_WS_PORT_BACKEND,
        ),
    )


def _suite_webclient_live_python_lifecycle() -> SuiteResult:
    """Web Client Python WebSocket lifecycle tests with owned services."""
    return _delegate_to_runner(
        name="web-client-live-websocket-connection",
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--python-lifecycle-only"],
        label="webclient runner (python-lifecycle)",
        extra_env=_webclient_live_env(
            suite_name="python-lifecycle",
            opcua_port=OPCUA_SERVER_PORT_WEB_CLIENT_LIFECYCLE,
            ws_port=WEB_CLIENT_WS_PORT_LIFECYCLE,
        ),
    )


def _suite_webclient_live_e2e_smoke() -> SuiteResult:
    """Web Client Playwright smoke tests with owned runtime ports."""
    return _delegate_to_runner(
        name="web-client-e2e-smoke",
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--playwright-smoke-only"],
        label="webclient runner (e2e-smoke)",
        extra_env=_webclient_live_env(
            suite_name="e2e-smoke",
            opcua_port=OPCUA_SERVER_PORT_WEB_CLIENT_E2E_SMOKE,
            ws_port=WEB_CLIENT_WS_PORT_E2E_SMOKE,
            ui_port=WEB_CLIENT_UI_PORT_E2E_SMOKE,
        ),
    )


def _suite_webclient_live_e2e_features() -> SuiteResult:
    """Web Client Playwright feature specs with owned runtime ports.

    The root timeout is intentionally larger than the Web Client runner's inner
    Playwright timeout. That lets the child runner produce JUnit, traces, and
    backend logs before the root runner's process-tree guard kills anything.
    """
    return _delegate_to_runner(
        name="web-client-e2e-features",
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--playwright-features-only"],
        label="webclient runner (e2e-features)",
        extra_env=_webclient_live_env(
            suite_name="e2e-features",
            opcua_port=OPCUA_SERVER_PORT_WEB_CLIENT_E2E_FEATURES,
            ws_port=WEB_CLIENT_WS_PORT_E2E_FEATURES,
            ui_port=WEB_CLIENT_UI_PORT_E2E_FEATURES,
            feature_workers=WEB_CLIENT_E2E_FEATURE_WORKERS,
        ),
        timeout=WEB_CLIENT_E2E_FEATURES_TIMEOUT,
    )


def _suite_webclient_live_e2e_regression() -> SuiteResult:
    """Web Client Playwright regression spec with owned runtime ports.

    Uses an explicit long timeout (WEB_CLIENT_E2E_REGRESSION_TIMEOUT) instead
    of the generic SUITE_TIMEOUT because the full regression journey - OPC UA
    server boot + WebSocket bridge + UI dev server + Playwright project run -
    legitimately exceeds the 600s default in CI (see Browser CI Image runs
    for SHAs 51cc18e / bad3bfa where this suite was killed at the default
    budget).
    """
    return _delegate_to_runner(
        name="web-client-e2e-regression",
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--playwright-regression-only"],
        label="webclient runner (e2e-regression)",
        extra_env=_webclient_live_env(
            suite_name="e2e-regression",
            opcua_port=OPCUA_SERVER_PORT_WEB_CLIENT_E2E_REGRESSION,
            ws_port=WEB_CLIENT_WS_PORT_E2E_REGRESSION,
            ui_port=WEB_CLIENT_UI_PORT_E2E_REGRESSION,
        ),
        timeout=WEB_CLIENT_E2E_REGRESSION_TIMEOUT,
    )


def _suite_webclient_docker_unit() -> SuiteResult:
    """Web Client in-image pytest+vitest — System Tests ``webclient-docker`` parity."""
    name = "web-client-docker-unit"
    docker = _find_cmd(["docker", "docker.exe"])
    if not docker:
        return SuiteResult(name, True, skipped=True, notes=["docker not in PATH"])
    preflight_note, lock_error = _docker_linux_preflight(docker)
    if lock_error and preflight_note:
        return SuiteResult(name, False, notes=[preflight_note])
    if preflight_note:
        return SuiteResult(name, True, skipped=True, notes=[preflight_note])

    return _delegate_to_runner(
        name=name,
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--docker-unit-only"],
        label="webclient runner (docker-unit-only)",
        extra_env={
            "IJT_WEB_TEST_RESULTS_DIR": str(WEB_CLIENT_RESULTS_DIR / "docker-unit"),
        },
        timeout=DOCKER_BUILD_TIMEOUT + 1200,
    )


def _suite_webclient_docker_smoke() -> SuiteResult:
    """Web Client container build/readiness smoke with an independent timeout."""
    name = "web-client-docker-smoke"
    docker = _find_cmd(["docker", "docker.exe"])
    if not docker:
        return SuiteResult(name, True, skipped=True, notes=["docker not in PATH"])
    preflight_note, lock_error = _docker_linux_preflight(docker)
    if lock_error and preflight_note:
        return SuiteResult(name, False, notes=[preflight_note])
    if preflight_note:
        return SuiteResult(name, True, skipped=True, notes=[preflight_note])

    # Smoke-only: unit is a separate suite (web-client-docker-unit) so packaging
    # regressions fail independently of HTTP smoke in the root summary.
    return _delegate_to_runner(
        name=name,
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--docker-smoke-only"],
        label="webclient runner (docker-smoke-only)",
        extra_env={
            "IJT_WEB_TEST_RESULTS_DIR": str(WEB_CLIENT_RESULTS_DIR / "docker-smoke"),
            "WEB_CLIENT_HTTP_PORT": str(WEB_CLIENT_UI_PORT_DOCKER_SMOKE),
            "WEB_CLIENT_WS_PORT": str(WEB_CLIENT_WS_PORT_DOCKER_SMOKE),
        },
        timeout=DOCKER_BUILD_TIMEOUT + 180,
    )


def _edge_executable_available() -> bool:
    """Return True when Microsoft Edge is installed on the current Windows host."""
    candidates = [_find_cmd(["msedge", "msedge.exe"])]
    for env_name in ("PROGRAMFILES(X86)", "PROGRAMFILES"):
        program_files = os.getenv(env_name)
        if program_files:
            candidates.append(
                str(Path(program_files) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
            )
    return any(candidate and Path(candidate).exists() for candidate in candidates)


def _suite_webclient_compatibility_smoke() -> SuiteResult:
    """Web Client Edge compatibility smoke; opt-in, Windows + Edge only."""
    name = "web-client-compatibility-smoke"
    if platform.system() != "Windows":
        return SuiteResult(name, True, skipped=True, notes=["Windows-only suite"])
    if not _edge_executable_available():
        return SuiteResult(name, True, skipped=True, notes=["Microsoft Edge not installed"])

    return _delegate_to_runner(
        name=name,
        runner_dir=WEB_CLIENT_DIR,
        phase_args=["--compatibility-smoke-only"],
        label="webclient runner (compatibility-smoke)",
        extra_env={"IJT_WEB_TEST_RESULTS_DIR": str(WEB_CLIENT_RESULTS_DIR / "compatibility-smoke")},
    )


# ---------------------------------------------------------------------------
# Suite registry
# ---------------------------------------------------------------------------


class SuiteGroup(StrEnum):
    """Closed scheduling buckets for root-runner suites.

    The suite ID tier is the primary validation mode. Static means no live
    infrastructure is required: no server process, no Docker, and no port
    binding. SuiteGroup is the orthogonal scheduling axis, so repo-level static
    checks can belong to REPO_CHECKS while still using the `repo-static-*` ID
    shape.
    """

    REPO_CHECKS = "repo-checks"
    PHASE1_STATIC = "phase1-static"
    PHASE1_PERFORMANCE = "phase1-performance"
    PHASE2_LIVE = "phase2-live"
    PHASE2_PACKAGE = "phase2-package"
    PHASE2_OPCUA_SECURITY = "phase2-opcua-security"
    PHASE2_WEB_LIVE = "phase2-web-live"
    PHASE2_WEB_COMPATIBILITY = "phase2-web-compatibility"


@dataclass(frozen=True)
class SuiteSpec:
    id: str
    display_name: str
    group: SuiteGroup
    runner: Callable[[], SuiteResult]


SUITE_RENAMED_GUIDANCE = "Suite IDs were renamed in Slice 1. Run --list for current IDs."

# Suite IDs follow <component>-<tier>[-<focus>...]. Match the longest known
# component first, then the longest tier phrase immediately after it. The tier
# is the primary validation mode; static means no live infrastructure. Repo
# checks use repo-static-* for that reason, while their SuiteGroup remains
# REPO_CHECKS.
SUITE_REGISTRY: dict[str, SuiteSpec] = {
    "repo-static-gitignore-check": SuiteSpec(
        id="repo-static-gitignore-check",
        display_name="Repo - Gitignore Check",
        group=SuiteGroup.REPO_CHECKS,
        runner=_suite_gitignore_sanity,
    ),
    "repo-static-markdown-leak-check": SuiteSpec(
        id="repo-static-markdown-leak-check",
        display_name="Repo - Markdown Leak Check",
        group=SuiteGroup.REPO_CHECKS,
        runner=_suite_md_hygiene,
    ),
    "repo-static-root-tests": SuiteSpec(
        id="repo-static-root-tests",
        display_name="Repo - Root Python Tests",
        group=SuiteGroup.REPO_CHECKS,
        runner=_suite_root_python_tests,
    ),
    "server-static": SuiteSpec(
        id="server-static",
        display_name="Server - Static Checks",
        group=SuiteGroup.PHASE1_STATIC,
        runner=_suite_server_static,
    ),
    "node-client-static": SuiteSpec(
        id="node-client-static",
        display_name="Node Client - Static + Unit",
        group=SuiteGroup.PHASE1_STATIC,
        runner=_suite_node_unit,
    ),
    "test-client-static": SuiteSpec(
        id="test-client-static",
        display_name="Test Client - Static + Unit",
        group=SuiteGroup.PHASE1_STATIC,
        runner=_suite_testclient_phase1,
    ),
    "performance-client-static": SuiteSpec(
        id="performance-client-static",
        display_name="Performance Client - Static + Unit",
        group=SuiteGroup.PHASE1_STATIC,
        runner=_suite_performance_unit,
    ),
    "console-client-static": SuiteSpec(
        id="console-client-static",
        display_name="Console Client - Static + Unit",
        group=SuiteGroup.PHASE1_STATIC,
        runner=_suite_console_unit,
    ),
    "web-client-static-python": SuiteSpec(
        id="web-client-static-python",
        display_name="Web Client - Static + Unit (Python)",
        group=SuiteGroup.PHASE1_STATIC,
        runner=_suite_webclient_python_unit,
    ),
    "web-client-static-js": SuiteSpec(
        id="web-client-static-js",
        display_name="Web Client - Static + Unit (JS)",
        group=SuiteGroup.PHASE1_STATIC,
        runner=_suite_webclient_js_unit,
    ),
    "web-client-performance": SuiteSpec(
        id="web-client-performance",
        display_name="Web Client - Private Envelope Performance (Isolated)",
        group=SuiteGroup.PHASE1_PERFORMANCE,
        runner=_suite_webclient_performance,
    ),
    "csharp-client-static": SuiteSpec(
        id="csharp-client-static",
        display_name="C# Client - Static + Unit",
        group=SuiteGroup.PHASE1_STATIC,
        runner=_suite_csharp_unit,
    ),
    "server-smoke": SuiteSpec(
        id="server-smoke",
        display_name="Server - Native Smoke (Port 40451)",
        group=SuiteGroup.PHASE2_LIVE,
        runner=_suite_server_smoke,
    ),
    "server-linux-package-smoke": SuiteSpec(
        id="server-linux-package-smoke",
        display_name="Server - Linux Package Smoke (Docker, Port 40465)",
        group=SuiteGroup.PHASE2_PACKAGE,
        runner=_suite_server_linux_package_smoke,
    ),
    "csharp-client-live": SuiteSpec(
        id="csharp-client-live",
        display_name="C# Client - Live OPC UA Integration",
        group=SuiteGroup.PHASE2_LIVE,
        runner=_suite_csharp_live,
    ),
    "console-client-live": SuiteSpec(
        id="console-client-live",
        display_name="Console Client - Live OPC UA Integration",
        group=SuiteGroup.PHASE2_LIVE,
        runner=_suite_console_live,
    ),
    "csharp-client-opcua-security-windows": SuiteSpec(
        id="csharp-client-opcua-security-windows",
        display_name="C# OPC UA Security - Windows",
        group=SuiteGroup.PHASE2_OPCUA_SECURITY,
        runner=_suite_csharp_opcua_security_windows,
    ),
    "csharp-client-opcua-security-linux": SuiteSpec(
        id="csharp-client-opcua-security-linux",
        display_name="C# OPC UA Security - Linux",
        group=SuiteGroup.PHASE2_OPCUA_SECURITY,
        runner=_suite_csharp_opcua_security_linux,
    ),
    "console-client-opcua-security-windows": SuiteSpec(
        id="console-client-opcua-security-windows",
        display_name="Console OPC UA Security - Windows",
        group=SuiteGroup.PHASE2_OPCUA_SECURITY,
        runner=_suite_console_opcua_security_windows,
    ),
    "console-client-opcua-security-linux": SuiteSpec(
        id="console-client-opcua-security-linux",
        display_name="Console OPC UA Security - Linux",
        group=SuiteGroup.PHASE2_OPCUA_SECURITY,
        runner=_suite_console_opcua_security_linux,
    ),
    "test-client-live-specification-tests": SuiteSpec(
        id="test-client-live-specification-tests",
        display_name="Test Client - Live Specification Tests",
        group=SuiteGroup.PHASE2_LIVE,
        runner=_suite_testclient_full,
    ),
    "performance-client-live": SuiteSpec(
        id="performance-client-live",
        display_name="Performance Client - Live Benchmark (Port 40485)",
        group=SuiteGroup.PHASE2_LIVE,
        runner=_suite_performance_live,
    ),
    "web-client-live-opcua-direct": SuiteSpec(
        id="web-client-live-opcua-direct",
        display_name="Web Client - Direct OPC UA Live Tests",
        group=SuiteGroup.PHASE2_WEB_LIVE,
        runner=_suite_webclient_live_python_opcua,
    ),
    "web-client-live-websocket-api": SuiteSpec(
        id="web-client-live-websocket-api",
        display_name="Web Client - WebSocket API Live Tests",
        group=SuiteGroup.PHASE2_WEB_LIVE,
        runner=_suite_webclient_live_python_backend,
    ),
    "web-client-live-websocket-connection": SuiteSpec(
        id="web-client-live-websocket-connection",
        display_name="Web Client - WebSocket Connection Live Tests",
        group=SuiteGroup.PHASE2_WEB_LIVE,
        runner=_suite_webclient_live_python_lifecycle,
    ),
    "web-client-e2e-smoke": SuiteSpec(
        id="web-client-e2e-smoke",
        display_name="Web Client - Browser Smoke",
        group=SuiteGroup.PHASE2_WEB_LIVE,
        runner=_suite_webclient_live_e2e_smoke,
    ),
    "web-client-e2e-features": SuiteSpec(
        id="web-client-e2e-features",
        display_name="Web Client - Browser Feature Coverage",
        group=SuiteGroup.PHASE2_WEB_LIVE,
        runner=_suite_webclient_live_e2e_features,
    ),
    "web-client-e2e-regression": SuiteSpec(
        id="web-client-e2e-regression",
        display_name="Web Client - Browser Regression Journey",
        group=SuiteGroup.PHASE2_WEB_LIVE,
        runner=_suite_webclient_live_e2e_regression,
    ),
    "web-client-docker-unit": SuiteSpec(
        id="web-client-docker-unit",
        display_name="Web Client - Docker In-Image Unit",
        group=SuiteGroup.PHASE2_WEB_LIVE,
        runner=_suite_webclient_docker_unit,
    ),
    "web-client-docker-smoke": SuiteSpec(
        id="web-client-docker-smoke",
        display_name="Web Client - Docker Image Smoke",
        group=SuiteGroup.PHASE2_WEB_LIVE,
        runner=_suite_webclient_docker_smoke,
    ),
    "web-client-compatibility-smoke": SuiteSpec(
        id="web-client-compatibility-smoke",
        display_name="Web Client - Edge Compatibility Smoke",
        group=SuiteGroup.PHASE2_WEB_COMPATIBILITY,
        runner=_suite_webclient_compatibility_smoke,
    ),
}

ALL_SUITE_KEYS: list[str] = list(SUITE_REGISTRY)


def _specs_for_groups(groups: set[SuiteGroup]) -> dict[str, SuiteSpec]:
    return {suite_id: spec for suite_id, spec in SUITE_REGISTRY.items() if spec.group in groups}


def phase1_specs() -> dict[str, SuiteSpec]:
    return _specs_for_groups({SuiteGroup.REPO_CHECKS, SuiteGroup.PHASE1_STATIC})


def phase1_performance_specs() -> dict[str, SuiteSpec]:
    private_mode = os.getenv("IJT_PRIVATE_MODULES", "auto").strip().lower()
    if private_mode == "skip":
        return {}
    if not _PRIVATE_ENVELOPE_PERFORMANCE_TEST.is_file():
        return {}
    return _specs_for_groups({SuiteGroup.PHASE1_PERFORMANCE})


def phase2_specs(*, include_opcua_security: bool = False) -> dict[str, SuiteSpec]:
    groups = {
        SuiteGroup.PHASE2_LIVE,
        SuiteGroup.PHASE2_PACKAGE,
        SuiteGroup.PHASE2_WEB_LIVE,
    }
    if include_opcua_security:
        groups.add(SuiteGroup.PHASE2_OPCUA_SECURITY)
    return _specs_for_groups(groups)


def _suite_display_name(suite_id: str) -> str:
    spec = SUITE_REGISTRY.get(suite_id)
    return spec.display_name if spec else suite_id


# ---------------------------------------------------------------------------
# Phase runners
# ---------------------------------------------------------------------------


def run_phase1(suites: dict[str, SuiteSpec]) -> list[SuiteResult]:
    """Run all Phase 1a suites in parallel; emit each result atomically as it completes."""
    _banner("PHASE 1a \u2014 Unit / Static tests  (parallel, no server required)")
    log.info(
        "\u25b6 Starting %d suites simultaneously: %s",
        len(suites),
        ", ".join(suites.keys()),
    )
    results: list[SuiteResult] = []

    with ThreadPoolExecutor(max_workers=len(suites), thread_name_prefix="phase1") as ex:
        future_to_key = {ex.submit(spec.runner): key for key, spec in suites.items()}
        for future in as_completed(future_to_key):
            key = future_to_key[future]
            try:
                result: SuiteResult = future.result()
            except Exception as exc:
                result = SuiteResult(key, False, output=f"[unexpected error: {exc}]\n")
            results.append(result)
            _emit_suite_output(result)

    return results


def run_phase1_performance(suites: dict[str, SuiteSpec]) -> list[SuiteResult]:
    """Run timing-sensitive suites serially after parallel Phase 1a completes."""
    _banner("PHASE 1b — Private Envelope performance  (isolated, serial)")
    results: list[SuiteResult] = []
    for key, spec in suites.items():
        log.info("▶ Starting isolated performance suite: %s", key)
        try:
            result = spec.runner()
        except Exception as exc:
            result = SuiteResult(key, False, output=f"[unexpected error: {exc}]\n")
        results.append(result)
        _emit_suite_output(result)
    return results


def _prepare_native_simulator(
    archive: Path | None = None,
    target: Path | None = None,
) -> None:
    """Ensure simulator package folders exist before parallel suites start.

    Uses :mod:`simulator_extract` (staging → atomic swap). When *archive* /
    *target* are omitted, every present ZIP under ``SERVER_DIR`` is prepared
    (Windows and Linux packages keep separate trees). Passing explicit paths
    keeps single-package behavior for callers and contract tests.
    """
    extract = import_simulator_extract(Path(__file__).resolve().parent / "scripts")
    if extract is None:
        raise RuntimeError(
            "scripts/simulator_extract.py is missing; a full IJT clone is required "
            "to prepare the native OPC UA simulator."
        )
    WINDOWS_ZIP_NAME = extract.WINDOWS_ZIP_NAME
    ensure_present_simulator_packages = extract.ensure_present_simulator_packages
    ensure_simulator_package = extract.ensure_simulator_package

    if archive is not None or target is not None:
        ensure_simulator_package(
            archive or (SERVER_DIR / WINDOWS_ZIP_NAME),
            target or _NATIVE_BINARY_WIN.parent,
            logger=log,
        )
        return
    ensure_present_simulator_packages(SERVER_DIR, logger=log)


def run_phase2(suites: dict[str, SuiteSpec]) -> list[SuiteResult]:
    """Run Phase 2 suites in parallel.

    Phase 1 completes before Phase 2 starts, so the Release 1 Node Client's
    Phase 1-only suite cannot overlap with server-smoke on port 40451.

    server-smoke validates the native/default server package on port 40451.
    server-linux-package-smoke validates the Linux ZIP through Docker on port
    40465 when Docker is running.
    Each Release 2 client suite delegates to its sub-project runner, which fully
    owns its OPC UA server lifecycle on a dedicated port:

        Console Client   → OPCUA_SERVER_PORT_CONSOLE_CLIENT (40461)
        Test Client      → OPCUA_SERVER_PORT_TEST_CLIENT    (40462)
        Web Client       → OPCUA_SERVER_PORT_WEB_CLIENT     (40463)
        C# Client        → OPCUA_SERVER_PORT_CSHARP_CLIENT  (40464)
        Linux package    → OPCUA_SERVER_PORT_SERVER_DOCKER  (40465)
        OPC UA security targets → dedicated ports           (40475-40478)

    Results are emitted as each suite completes; order is non-deterministic
    (fastest finishes first).
    """
    _banner("PHASE 2 \u2014 Live / Integration tests  (parallel, dedicated ports per suite)")
    log.info(
        "\u25b6 Starting %d suites simultaneously: %s",
        len(suites),
        ", ".join(suites.keys()),
    )
    results: list[SuiteResult] = []
    WEB_CLIENT_RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    _prepare_native_simulator()

    with ThreadPoolExecutor(max_workers=len(suites), thread_name_prefix="phase2") as ex:
        future_to_key = {ex.submit(spec.runner): key for key, spec in suites.items()}
        for future in as_completed(future_to_key):
            key = future_to_key[future]
            log.info("\u25c0 Phase 2 suite completed: %s", key)
            try:
                result: SuiteResult = future.result()
            except Exception as exc:
                result = SuiteResult(key, False, output=f"[unexpected error: {exc}]\n")
            _emit_suite_output(result)
            results.append(result)

    return results


# ---------------------------------------------------------------------------
# Final summary table
# ---------------------------------------------------------------------------


def _print_summary(results: list[SuiteResult], total_time: float) -> int:  # noqa: C901
    """Print a structured summary table grouped by phase.

    Layout (single-line box drawing, Unicode):

        ┌──────────────────────┬────────┬──────────┬──────────────────────┐
        │ Suite                │ Status │     Time │ Detail               │
        ├──────────────────────┴────────┴──────────┴──────────────────────┤
        │  GHA / Repo Checks                                               │
        ├──────────────────────┬────────┬──────────┬──────────────────────┤
        │ GHA actionlint       │  PASS  │     0.0s │ 3 workflow(s) valid  │
        │ GHA zizmor           │  PASS  │     0.2s │ 0 finding(s), none high/critical │
        ├──────────────────────┴────────┴──────────┴──────────────────────┤
        │  Phase 1a — Unit & Static                                        │
        ├──────────────────────┬────────┬──────────┬──────────────────────┤
        │ node                 │  PASS  │   160.8s │ 705 passed           │
        ├──────────────────────┼────────┼──────────┼──────────────────────┤
        │ TOTAL                │        │   732.6s │ 14 suites  ✔ 13 ...  │
        └──────────────────────┴────────┴──────────┴──────────────────────┘
    """
    _banner("FINAL SUMMARY")

    repo_check_names = {
        suite_id
        for suite_id, spec in SUITE_REGISTRY.items()
        if spec.group is SuiteGroup.REPO_CHECKS
    }
    phase1_names = {
        suite_id
        for suite_id, spec in SUITE_REGISTRY.items()
        if spec.group is SuiteGroup.PHASE1_STATIC
    }
    phase1_performance_names = {
        suite_id
        for suite_id, spec in SUITE_REGISTRY.items()
        if spec.group is SuiteGroup.PHASE1_PERFORMANCE
    }
    phase2_names = set(phase2_specs(include_opcua_security=True))
    registered_names = set(SUITE_REGISTRY)

    gha_rows = [r for r in results if r.name not in registered_names or r.name in repo_check_names]
    p1_rows = [r for r in results if r.name in phase1_names]
    p1_performance_rows = [r for r in results if r.name in phase1_performance_names]
    p2_rows = [r for r in results if r.name in phase2_names]

    def _detail_for_row(result: SuiteResult) -> str:
        if result.counts:
            return result.counts
        if result.notes:
            return result.notes[0]
        return "Not reported"

    # ── Column content widths (each cell = " {content} " → adds 2 chars) ──────
    nw = max(max((len(_suite_display_name(r.name)) for r in results), default=14), 18)
    sw = 10  # "Status" / center-padded "PASS", "INCOMPLETE" etc.
    tw = 8  # time right-aligned                   → 10 chars per cell total
    test_totals = _test_outcome_counts_from_results(results)
    total_test_detail = _format_total_test_outcomes(test_totals)
    # Detail column: auto-sized to fit details (min 38, capped at 76 so long
    # failure notes wrap cleanly onto continuation rows instead of stretching
    # the table past normal terminal widths).
    max_dw = 76
    _all_details: list[str] = []
    for _r in results:
        _det = _detail_for_row(_r)
        _all_details.append(_det)
        for _note in _r.notes if _r.counts else _r.notes[1:]:
            _all_details.append(f"  \u2514 {_note}")
    n_pass = sum(1 for r in results if r.status is SuiteStatus.PASSED)
    n_skip = sum(1 for r in results if r.status is SuiteStatus.SKIPPED)
    n_fail = sum(1 for r in results if r.status is SuiteStatus.FAILED)
    n_incomplete = sum(1 for r in results if r.status is SuiteStatus.INCOMPLETE)
    n_required_skip = sum(1 for r in results if r.status is SuiteStatus.SKIPPED and r.required)
    n_optional_skip = n_skip - n_required_skip
    suite_totals = (
        f"{len(results)} total suites; {n_pass} passed, {n_fail} failed, {n_skip} skipped"
    )
    if n_incomplete:
        suite_totals = f"{suite_totals}, {n_incomplete} incomplete"
    _all_details.extend([suite_totals, f"  \u2514 {total_test_detail}"])
    dw = min(max(max((len(d) for d in _all_details), default=14), 38), max_dw)

    def _wrap_detail(
        text: str, *, initial_indent: str = "", subsequent_indent: str = "  "
    ) -> list[str]:
        wrapped = textwrap.wrap(
            text,
            width=dw,
            initial_indent=initial_indent,
            subsequent_indent=subsequent_indent,
            break_long_words=True,
            break_on_hyphens=False,
        )
        return wrapped or [initial_indent]

    # Visible chars between the two outer │ borders in a spanning (section) row:
    #   (nw+2) + │ + (sw+2) + │ + (tw+2) + │ + (dw+2) = nw+sw+tw+dw+11
    span_w = nw + sw + tw + dw + 11

    # ── Box-drawing characters ─────────────────────────────────────────────────
    H = "\u2500"
    V = "\u2502"  # ─  │
    TL = "\u250c"
    TR = "\u2510"  # ┌  ┐
    BL = "\u2514"
    BR = "\u2518"  # └  ┘
    LM = "\u251c"
    RM = "\u2524"  # ├  ┤
    TT = "\u252c"
    BT = "\u2534"
    CR = "\u253c"  # ┬  ┴  ┼

    def _hcols(lc: str, mid: str, r: str) -> str:
        """4-column separator (mid char at every junction)."""
        return f"  {lc}{H * (nw + 2)}{mid}{H * (sw + 2)}{mid}{H * (tw + 2)}{mid}{H * (dw + 2)}{r}"

    def _hclose(lc: str, r: str) -> str:
        """Merge columns into a full-width span (┴ closes each column above)."""
        return f"  {lc}{H * (nw + 2)}{BT}{H * (sw + 2)}{BT}{H * (tw + 2)}{BT}{H * (dw + 2)}{r}"

    def _hopen(lc: str, r: str) -> str:
        """Re-open columns from a span (┬ opens each column below)."""
        return f"  {lc}{H * (nw + 2)}{TT}{H * (sw + 2)}{TT}{H * (tw + 2)}{TT}{H * (dw + 2)}{r}"

    def _row(name: str, scell: str, time_str: str, detail: str) -> str:
        """One data row. `scell` must be exactly sw+2 visible chars (ANSI OK)."""
        n = f" {name[:nw]:<{nw}} "
        t = f" {time_str[:tw]:>{tw}} "
        d = f" {detail[:dw]:<{dw}} "
        return f"  {V}{n}{V}{scell}{V}{t}{V}{d}{V}"

    def _scell(r: SuiteResult) -> str:
        """Coloured status badge — exactly sw+2 visible chars."""
        if r.status is SuiteStatus.FAILED:
            label, colour = "FAIL", "\033[91m"
        elif r.status is SuiteStatus.INCOMPLETE:
            label, colour = "INCOMPLETE", "\033[93m"
        elif r.status is SuiteStatus.SKIPPED:
            label, colour = "SKIP", "\033[93m"
        else:
            label, colour = "PASS", "\033[92m"
        return _c(colour, f" {label:^{sw}} ")

    def _section_row(label: str) -> str:
        """Full-width row with a bold group label (spanning all columns)."""
        content = f"  {label}"
        padded = content + " " * max(0, span_w - len(content))
        text = _c("\033[1m", padded) if _USE_COLOUR else padded
        return f"  {V}{text}{V}"

    blank_s = f" {'':{sw}} "  # sw+2 spaces — blank status cell

    out = sys.stdout.write
    overall = 0

    # ── Header ────────────────────────────────────────────────────────────────
    out(_hcols(TL, TT, TR) + "\n")
    out(_row("Suite", f" {'Status':^{sw}} ", "Time", "Detail") + "\n")

    # ── One group of rows (GHA / Phase 1a / Phase 1b / Phase 2) ───────────────
    def _emit_group(label: str, rows: list[SuiteResult]) -> None:
        nonlocal overall
        if not rows:
            return
        out(_hclose(LM, RM) + "\n")  # ├──┴──┴──┴──┤  collapse columns
        out(_section_row(label) + "\n")  # │  Label     │
        out(_hopen(LM, RM) + "\n")  # ├──┬──┬──┬──┤  re-open columns
        for r in rows:
            if r.status is SuiteStatus.FAILED:
                overall = 1
            t = f"{r.duration:.1f}s"
            det_lines = _wrap_detail(_detail_for_row(r))
            out(_row(_suite_display_name(r.name), _scell(r), t, det_lines[0]) + "\n")
            for cont in det_lines[1:]:
                out(_row("", blank_s, "", cont) + "\n")
            # Show extra notes as indented continuation rows
            extra = r.notes if r.counts else r.notes[1:]
            for note in extra:
                for line in _wrap_detail(
                    note, initial_indent="  \u2514 ", subsequent_indent="    "
                ):
                    out(_row("", blank_s, "", line) + "\n")

    _emit_group("GHA / Repo Checks", gha_rows)
    _emit_group("Phase 1a — Unit & Static (Parallel)", p1_rows)
    _emit_group("Phase 1b — Private Envelope Performance (Isolated)", p1_performance_rows)
    _emit_group("Phase 2 — Live / Integration", p2_rows)

    # ── Totals row ────────────────────────────────────────────────────────────
    out(_hcols(LM, CR, RM) + "\n")
    total_lines = _wrap_detail(suite_totals)
    out(_row("TOTAL TIME (Parallel)", blank_s, f"{total_time:.1f}s", total_lines[0]) + "\n")
    for cont in total_lines[1:]:
        out(_row("", blank_s, "", cont) + "\n")
    for line in _wrap_detail(
        total_test_detail, initial_indent="  \u2514 ", subsequent_indent="    "
    ):
        out(_row("", blank_s, "", line) + "\n")
    out(_hcols(BL, BT, BR) + "\n\n")

    # ── Verdict ───────────────────────────────────────────────────────────────
    slowest = sorted(results, key=lambda result: result.duration, reverse=True)[:3]
    if slowest:
        out("  Slowest suites:\n")
        for index, result in enumerate(slowest, start=1):
            out(f"    {index}. {_suite_display_name(result.name)} ({result.duration:.1f}s)\n")
    # Explicit full-run exit policy:
    #   0: Every required suite executed and passed (legitimate optional test
    #      skips inside a passing suite and optional local pre-flight skips are
    #      permitted).
    #   1: Any suite failed, was incomplete, or any required suite was skipped.
    if n_fail > 0:
        overall = 1
        out(_c("\033[91m\033[1m", "  \u2718  ONE OR MORE SUITES FAILED\n"))
    elif n_incomplete > 0:
        overall = 1
        extra_skip = f", {n_skip} skipped" if n_skip else ""
        out(
            _c(
                "\033[91m\033[1m",
                f"  \u2718  RUN INCOMPLETE \u2014 {n_incomplete} incomplete{extra_skip}\n",
            )
        )
    elif n_required_skip > 0:
        overall = 1
        noun = "suite" if n_required_skip == 1 else "suites"
        out(
            _c(
                "\033[93m\033[1m",
                f"  \u2718  NOT FULLY VALIDATED \u2014 {n_required_skip} required {noun} skipped\n",
            )
        )
    elif n_optional_skip > 0:
        overall = 0
        out(
            _c(
                "\033[92m\033[1m",
                f"  \u2714  ALL REQUIRED SUITES PASSED ({n_optional_skip} optional skipped)\n",
            )
        )
    else:
        overall = 0
        out(_c("\033[92m\033[1m", "  \u2714  ALL TESTS PASSED\n"))
    out("\u2550" * 66 + "\n\n")
    sys.stdout.flush()
    return overall


def _timing_mode(args: argparse.Namespace) -> str:
    if args.suite:
        return f"suite:{args.suite}"
    if args.phase1:
        return "phase1"
    if args.phase2:
        return "phase2+opcua-security" if args.opcua_security else "phase2"
    return "full+opcua-security" if args.opcua_security else "full"


def _write_timing_artifacts(results: list[SuiteResult], total_time: float, mode: str) -> None:
    """Write local timing JSON without changing the test verdict."""
    try:
        payload = local_runner_timing_payload(
            results=results,
            total_seconds=total_time,
            mode=mode,
        )
        paths = write_timing_bundle(payload, ROOT / "test-results" / "timing")
        log.info("Timing JSON: %s", paths["aggregate"])
    except Exception as exc:
        log.warning("Timing JSON could not be written: %s", exc)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_all_tests.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--phase1",
        action="store_true",
        help="Phase 1a + 1b only: parallel unit/static checks plus isolated private performance",
    )
    group.add_argument(
        "--phase2",
        action="store_true",
        help="Phase 2 only: server smoke, Linux package Docker smoke, and live client tests",
    )
    group.add_argument(
        "--suite",
        metavar="{" + "|".join(ALL_SUITE_KEYS) + "}",
        help="Run a single named suite and exit",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable DEBUG-level logging",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List all available suite names and exit",
    )
    parser.add_argument(
        "--opcua-security",
        action="store_true",
        help=(
            "Include the opt-in C#/Console OPC UA security targets in a full "
            "or --phase2 run. Individual targets can also be run with --suite."
        ),
    )
    parser.add_argument(
        "--ci-mode",
        action="store_true",
        help=(
            "Run as if executing in GitHub CI: sets CI=1 before any suite runs. "
            "Local Python runners still use an IJT-owned CI mirror venv; only "
            "GITHUB_ACTIONS=true or IS_DOCKER=true may use sys.executable directly."
        ),
    )
    parser.add_argument(
        "--parallel-targets",
        action="store_true",
        help="Run alongside isolated controller terminals with automatic Test Client preparation.",
    )
    parser.add_argument(
        "--private-modules",
        choices=_PRIVATE_MODULE_POLICY_CHOICES,
        default=None,
        help=(
            "Forward private-module policy to delegated runners: auto=default "
            "(run optional checks when the submodule is present, silently skip when absent), "
            "skip=never run optional checks, require=fail when unavailable"
        ),
    )
    parser.add_argument(
        "--internal-private-modules",
        action="store_true",
        help="Convenience alias for --private-modules=require",
    )
    return parser


def _print_suite_list() -> None:
    groups = [
        (
            SuiteGroup.REPO_CHECKS,
            "Repo check suites (pre-flight, no live infrastructure):",
        ),
        (
            SuiteGroup.PHASE1_STATIC,
            "Phase 1a static/unit suites (parallel, no server):",
        ),
        (
            SuiteGroup.PHASE1_PERFORMANCE,
            "Phase 1b private performance suites (isolated, serial):",
        ),
        (
            SuiteGroup.PHASE2_LIVE,
            "Phase 2 live suites (parallel, dedicated ports per suite):",
        ),
        (
            SuiteGroup.PHASE2_PACKAGE,
            "Phase 2 package suites (parallel, Docker/package validation):",
        ),
        (
            SuiteGroup.PHASE2_OPCUA_SECURITY,
            "Opt-in OPC UA security suites (use --opcua-security or --suite):",
        ),
        (
            SuiteGroup.PHASE2_WEB_LIVE,
            "Phase 2 Web live suites (parallel, isolated Web runtime ports):",
        ),
        (
            SuiteGroup.PHASE2_WEB_COMPATIBILITY,
            "Opt-in Web compatibility suites (not part of the default run):",
        ),
    ]
    for group, label in groups:
        specs = [spec for spec in SUITE_REGISTRY.values() if spec.group is group]
        if not specs:
            continue
        print(label)
        for spec in specs:
            print(f"  {spec.id:<38} {spec.display_name}")


def _validate_suite_arg(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.suite and args.suite not in SUITE_REGISTRY:
        parser.error(f"unknown suite: {args.suite}\n{SUITE_RENAMED_GUIDANCE}")
    if args.phase1 and args.opcua_security:
        parser.error("--opcua-security requires a full run or --phase2")
    if args.suite and args.opcua_security:
        parser.error(
            "--opcua-security is not needed with --suite; select the OPC UA security suite directly"
        )
    if args.internal_private_modules and args.private_modules:
        parser.error("--internal-private-modules cannot be combined with --private-modules")


def _configure_stdio_utf8() -> None:
    """Use UTF-8 for runner output before argparse can print help text."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with contextlib.suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    _configure_stdio_utf8()
    parser = _build_parser()
    args = parser.parse_args()
    _validate_suite_arg(parser, args)

    os.environ["IJT_ROOT_PARALLEL_TARGETS"] = "1" if args.parallel_targets else "0"
    if args.ci_mode:
        # Force the CI codepath in every child runner so local runs surface bugs
        # that would otherwise only show up in GitHub Actions. Python sub-runners
        # still use an IJT-owned local CI-mode venv unless they are already in
        # GitHub Actions or Docker.
        os.environ["CI"] = "1"

    private_module_mode = (
        "require"
        if args.internal_private_modules
        else (args.private_modules or os.getenv("IJT_PRIVATE_MODULES", "auto"))
    )
    private_module_mode = private_module_mode.strip().lower()
    if private_module_mode not in _PRIVATE_MODULE_POLICY_CHOICES:
        parser.error(
            "invalid private-module mode. Use one of: " + ", ".join(_PRIVATE_MODULE_POLICY_CHOICES)
        )
    os.environ["IJT_PRIVATE_MODULES"] = private_module_mode

    if args.list:
        _print_suite_list()
        return 0

    _cleanup_caches(REPO_ROOT)  # pre-run: clear stale caches from interrupted runs
    _setup_logging(verbose=args.verbose)

    global _USE_COLOUR
    _USE_COLOUR = sys.stdout.isatty() and (os.name != "nt" or _enable_ansi_windows())

    _banner("IJT Repository Test Runner")
    log.info("Python    : %s", sys.version.split()[0])
    log.info("Platform  : %s", platform.platform())
    log.info("Repo root : %s", REPO_ROOT)
    ci_active = IS_CI or bool(os.getenv("CI"))
    ci_note = " (forced via --ci-mode)" if args.ci_mode else ""
    log.info("CI        : %s%s", ci_active, ci_note)
    log.info("Private modules: %s", private_module_mode)
    log.info("Timeout   : %ds per suite", SUITE_TIMEOUT)

    # Pre-flight tool checks -- warn only, suites fail naturally if tools missing
    _check_tool([sys.executable, "--version"], "python")
    _check_tool(["git", "--version"], "git")
    _check_tool(["dotnet", "--version"], "dotnet")
    _check_tool(["docker", "--version"], "docker")
    npm = _find_cmd(["npm", "npm.cmd"])
    if npm:
        _check_tool([npm, "--version"], "npm")
    else:
        log.warning("npm/node not found -- JS unit tests will be skipped")

    t_total = time.monotonic()
    all_results: list[SuiteResult] = []

    try:
        # -- Single-suite shortcut -------------------------------------------
        if args.suite:
            spec = SUITE_REGISTRY[args.suite]
            log.info("Running single suite: %s", args.suite)
            result = spec.runner()
            _emit_suite_output(result)
            total_time = time.monotonic() - t_total
            _write_timing_artifacts([result], total_time, _timing_mode(args))
            if result.status is SuiteStatus.INCOMPLETE:
                detail = "; ".join(result.notes) if result.notes else result.output
                log.error("Requested suite %s was INCOMPLETE: %s", args.suite, detail)
                return 1
            if result.status is SuiteStatus.SKIPPED:
                detail = "; ".join(result.notes) if result.notes else result.output
                log.error("Requested suite %s was NOT VALIDATED: %s", args.suite, detail)
                return 1
            return 0 if result.status is SuiteStatus.PASSED else 1

        # -- Pre-flight + Phase 1a + Phase 1b -------------------------------
        if not args.phase2:
            _banner("PRE-FLIGHT \u2014 GHA Workflow Validation  (root-level checks)")
            gha_results = _run_gha_checks()
            all_results.extend(gha_results)
            p1 = run_phase1(phase1_specs())
            all_results.extend(p1)
            p1_performance = run_phase1_performance(phase1_performance_specs())
            all_results.extend(p1_performance)

        # -- Phase 2 (parallel — each sub-runner owns its server) ------------
        if not args.phase1:
            p2 = run_phase2(phase2_specs(include_opcua_security=args.opcua_security))
            all_results.extend(p2)

    finally:
        _cleanup_caches(ROOT)  # always runs: normal exit, Ctrl+C, or exception

    total_time = time.monotonic() - t_total
    _write_timing_artifacts(all_results, total_time, _timing_mode(args))
    rc = _print_summary(all_results, total_time)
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
    _SKIP = {"node_modules", ".git", ".state", "test-results"}
    protected_clients = {TEST_CLIENT_DIR.resolve(), CONSOLE_DIR.resolve()}
    _CACHE_DIRS = {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "htmlcov",
        "pki",
        "PKI",
        "tmp",  # sub-runner workspace (tmp/pytest/, tmp/server_instance_*/); recreated on next run
    }
    for dirpath, dirs, files in os.walk(root, topdown=True):
        dirs[:] = [
            d
            for d in dirs
            if d not in _SKIP
            and not d.startswith(".venv")
            and not d.startswith("venv")
            and (Path(dirpath) / d).resolve() not in protected_clients
        ]
        for d in list(dirs):
            if d in _CACHE_DIRS or d.startswith("pytest-cache-files-") or d.startswith(".dotnet"):
                _force_rmtree(Path(dirpath) / d)
                dirs.remove(d)
        for f in files:
            if f == ".coverage" or f.startswith(".coverage.") or f.endswith(".pyc"):
                with contextlib.suppress(OSError):
                    (Path(dirpath) / f).unlink(missing_ok=True)


def _owned_main() -> int:
    args = _build_parser().parse_args()
    locks = REPO_ROOT / ".state" / "runner-ownership"
    try:
        with (
            resource_lock(locks / "root.lock"),
            resource_lock(locks / "checkout.lock", shared=args.parallel_targets),
        ):
            return main()
    except (OSError, ValueError, RuntimeError) as exc:
        log.error("Root runner ownership failed: %s", exc)
        return 2


def entrypoint() -> int:
    if any(flag in sys.argv[1:] for flag in ("--help", "-h", "--list")):
        return main()
    if os.getenv("GITHUB_ACTIONS") == "true" or os.getenv("IS_DOCKER") == "true":
        return _owned_main()
    parser = _build_parser()
    _validate_suite_arg(parser, parser.parse_args())
    directory = (
        REPO_ROOT
        / ".state"
        / "tools"
        / f"root-tests-py{sys.version_info.major}{sys.version_info.minor}"
    )
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    try:
        if not environment_python(directory).is_file():
            print("Preparing isolated root test tooling...", flush=True)
        python = ensure_requirements_environment(
            REPO_ROOT,
            [REPO_ROOT / "tests" / "requirements.txt"],
            ["pytest", "yaml", "defusedxml"],
            name="root-tests",
        )
        if Path(sys.prefix).resolve() != directory.resolve():
            return subprocess.run(  # noqa: S603 - managed interpreter and this runner
                [str(python), str(Path(__file__).resolve()), *sys.argv[1:]],
                cwd=REPO_ROOT,
                check=False,
            ).returncode
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        log.error("Root Python tooling preparation failed: %s", exc)
        return 1
    return _owned_main()


if __name__ == "__main__":
    sys.exit(entrypoint())
