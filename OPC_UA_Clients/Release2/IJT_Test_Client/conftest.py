"""
conftest.py — Session and module-scoped pytest fixtures for the OPC UA IJT test suite.
Session fixtures are created once per test run and shared across all tests that
perform read-only address-space discovery.
opcua_client is module-scoped — one OPC UA connection per test file.  This cuts
CI time from ~27 min to ~7 min by avoiding ~400 individual connection handshakes
(each takes ~3 s on GitHub Actions Windows runners).
Simulator subscription clients are module-scoped for speed. Real-target
subscription clients are function-scoped because controller implementations can
become unstable when many subscriptions are recycled on one connection.
All async fixtures require pytest-asyncio with asyncio_mode = "auto" (pyproject.toml).
Design rules enforced here:
  - JoiningSystem is discovered by HasTypeDefinition, never by browse name.
  - Namespace indices are resolved once and cached in ns_indices dict.
  - Two separate client fixtures prevent asyncua concurrency issues with subscriptions.
  - Module-scoped clients depend on session_client (not managed_server) so that
    the modern DataTypeDefinition loader runs exactly once per session, not once
    per module.
    This cuts per-test connection overhead from ~4 s to ~0.5 s.
"""
# pylint: disable=redefined-outer-name,unused-argument,broad-exception-caught

import contextlib
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest
import pytest_asyncio
from asyncua import Client
from asyncua.common.node import Node as UANode

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.dont_write_bytecode = True

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from opcua_session_policy_loader import load_shared_session_policy

from helpers.cu_coverage_report import CuCoverageReportRecorder
from helpers.profile_loader import (
    ExplicitManifestError,
    get_skip_reason,
    load_all_cus_from_facets,
    load_capability_claims,
    resolve_session_manual_required_cus,
    resolve_session_supported_cus,
    selected_manifest_path,
    unreviewed_cus,
)
from helpers.sut_manifest import load_sut_manifest, manifest_change_reason, manifest_file_sha256

_session_policy = load_shared_session_policy(__file__)
connect_opcua_client = _session_policy.connect_client
disconnect_opcua_client = _session_policy.disconnect_client
load_shared_ijt_type_definitions = _session_policy.load_ijt_type_definitions

# Tests create synthetic modules below tmp/ while validating report generation.
# Never collect runner-managed artifacts as part of the product test suite.
collect_ignore = ["tmp"]

# Loaded once at collection time — all tests see the same supported-CU set.
# None means "no manifest selected and no usable facet catalogue" — all tests run.
# frozenset() means "manifest present but no CUs claimed" — all CU-gated tests skip.
# Select the manifest via the OPCUA_CAPABILITIES_FILE env var; a selected manifest
# that cannot be read fails configuration instead of disabling gating.
_SUPPORTED_CUS: frozenset[str] | None = None
_WORKFLOW_EXCLUDED_CUS: frozenset[str] = frozenset()
_UNREVIEWED_CUS: frozenset[str] = frozenset()
_MANIFEST_REVIEW = pytest.StashKey[tuple[Path, str, bool] | None]()
_PROMPTED_CREDENTIAL_CACHE: dict[tuple[str, str], object] = {}
_CAPTURE_MANAGER = None


def _manifest_review_issue(config) -> str | None:
    snapshot = config.stash.get(_MANIFEST_REVIEW, None)
    if snapshot is None:
        return None
    path, digest, _ = snapshot
    selected = selected_manifest_path()
    if selected is None or selected.resolve() != path:
        return "Selected SUT manifest changed during this run. No workflow operations are permitted."
    return manifest_change_reason(path, digest)


def _deletes_disabled() -> bool:
    """Return True when the test session must preserve existing temp artifacts."""
    return os.environ.get("IJT_RUNNER_NO_DELETE", "").strip().lower() in {"1", "true", "yes", "on"}


def _manifest_allows_manual_steps(loaded_manifest) -> bool:
    return bool(
        loaded_manifest is not None
        and loaded_manifest.data.get("execution_policy", {}).get("allow_manual_steps", False)
    )


def pytest_configure(config):
    """Register markers, load server capability profile, and set up fixture paths.

    Reads the selected SUT manifest (OPCUA_CAPABILITIES_FILE) once. A manifest
    that is selected but missing, unreadable, or invalid aborts configuration
    with a UsageError. Tests decorated with @pytest.mark.requires_cu(CU.SOME_KEY)
    are automatically skipped when that key is absent from the loaded supported-CU
    set — they are never failed just because a feature is not implemented on the
    server under test.
    """
    global _CAPTURE_MANAGER, _SUPPORTED_CUS, _WORKFLOW_EXCLUDED_CUS  # noqa: PLW0603  # pylint: disable=global-statement

    logging.getLogger("asyncua").setLevel(logging.ERROR)
    _CAPTURE_MANAGER = config.pluginmanager.getplugin("capturemanager")

    config.addinivalue_line(
        "markers",
        "requires_cu(cu_key, ...): skip this test if the given conformance unit "
        "key(s) are not supported per the active capability declaration",
    )
    config.addinivalue_line(
        "markers",
        "requires_dependency_cu(cu_key, ...): skip this test when a prerequisite "
        "conformance unit is outside the active server profile",
    )
    config.addinivalue_line(
        "markers",
        "workbook_ref(sheet, rows, route=None): exact workbook obligations, optionally bound to an executed evidence route",
    )
    config.addinivalue_line("markers", "live: requires a live OPC UA server")
    config.addinivalue_line("markers", "conformance: IJT conformance unit test")
    config.addinivalue_line("markers", "negative: negative / error-path test")
    config.addinivalue_line("markers", "opcua_core: OPC UA core service probe, not official IJT CU evidence")
    config.addinivalue_line("markers", "simulation: requires the OPC UA IJT Server Simulator")
    config.addinivalue_line(
        "markers",
        "performance: end-to-end latency / throughput benchmark (requires a live OPC UA server)",
    )

    _project_root = Path(__file__).resolve().parent
    # Use a process-specific repo-local basetemp so nested pytest runs cannot
    # delete or replace their parent's temporary directory.
    _use_system = os.environ.get("IJT_USE_SYSTEM_BASETEMP", "").lower() in {"1", "true", "yes"}
    if config.option.basetemp is None and not _use_system:
        _basetemp_chosen = None
        _pid = os.getpid()
        _tmp_root = Path(os.environ.get("IJT_ISOLATED_RUN_TMP", str(_project_root / "tmp")))
        for _candidate in (f"pytest_session_{_pid}",):
            _candidate_path = _tmp_root / _candidate
            try:
                if _candidate_path.exists():
                    if _deletes_disabled():
                        continue
                    shutil.rmtree(_candidate_path)
                _candidate_path.mkdir(parents=True)
                _probe = _candidate_path / ".acl_probe"
                _probe.write_text("ok")
                if not _deletes_disabled():
                    _probe.unlink()
                _ = list(_candidate_path.iterdir())
                _basetemp_chosen = _candidate_path
                break
            except OSError:
                continue
        if _basetemp_chosen is None:
            with contextlib.suppress(OSError):
                _tmp_root.mkdir(parents=True, exist_ok=True)
                _auto = Path(tempfile.mkdtemp(dir=_tmp_root, prefix="pytest_auto_"))
                _basetemp_chosen = _auto
        if _basetemp_chosen is None:
            sys.stderr.write(
                "\n[conftest] WARNING: all local tmp/ candidates are ACL-locked. "
                "Falling back to system temp. Set IJT_USE_SYSTEM_BASETEMP=1 to silence this.\n"
            )
        if _basetemp_chosen is not None:
            config.option.basetemp = str(_basetemp_chosen)
    _project_root.joinpath("tests", "fixtures").mkdir(parents=True, exist_ok=True)

    config.stash[_MANIFEST_REVIEW] = None
    path = selected_manifest_path()
    if path is not None:
        supplied_hash = os.environ.get("OPCUA_TARGET_MANIFEST_SHA256")
        try:
            digest = supplied_hash or manifest_file_sha256(path)
        except OSError as exc:
            raise pytest.UsageError(f"Cannot review the selected SUT manifest: {exc}") from exc
        issue = manifest_change_reason(path, digest)
        if issue:
            raise pytest.UsageError(issue)
        config.stash[_MANIFEST_REVIEW] = (path.resolve(), digest, not supplied_hash)
        if not supplied_hash:
            os.environ["OPCUA_TARGET_MANIFEST_SHA256"] = digest

    try:
        _SUPPORTED_CUS = resolve_session_supported_cus()
        global _UNREVIEWED_CUS
        _UNREVIEWED_CUS = unreviewed_cus(load_capability_claims(path)) if path is not None else frozenset()
    except ExplicitManifestError as exc:
        # An explicitly selected manifest is a claim statement. Refusing to start
        # is the only safe response: continuing would silently score the run
        # against a claim scope nobody configured.
        raise pytest.UsageError(str(exc)) from exc
    issue = _manifest_review_issue(config)
    if issue:
        raise pytest.UsageError(issue)
    if _UNREVIEWED_CUS:
        sys.stderr.write(
            "\n[conftest] New catalogue CUs are unreviewed and disabled: "
            + ", ".join(sorted(_UNREVIEWED_CUS))
            + ". Approved tests continue. Newer catalogue coverage remains INCOMPLETE. "
            "Review controller documentation before adding capability_claims.cu_overrides entries. "
            "Do not guess unsupported when support is unknown.\n"
        )

    _WORKFLOW_EXCLUDED_CUS = frozenset(
        key.strip() for key in os.environ.get("OPCUA_TARGET_EXCLUDED_CUS", "").split(",") if key.strip()
    )
    if _WORKFLOW_EXCLUDED_CUS:
        logging.getLogger(__name__).info(
            "Target Server result scope excludes %d non-applicable CUs",
            len(_WORKFLOW_EXCLUDED_CUS),
        )

    loaded_manifest = load_sut_manifest(path) if path is not None else None
    execution_mode = os.environ.get("OPCUA_TARGET_SERVER_MODE", "").strip() or (
        str(loaded_manifest.data.get("execution_policy", {}).get("default_mode", "automated"))
        if loaded_manifest is not None
        else "automated"
    )
    allow_manual_steps = _manifest_allows_manual_steps(loaded_manifest)
    config.pluginmanager.register(
        CuCoverageReportRecorder(
            root=_project_root,
            all_cus=load_all_cus_from_facets(),
            supported_cus=_SUPPORTED_CUS,
            unreviewed_cus=_UNREVIEWED_CUS,
            manual_required_cus=resolve_session_manual_required_cus(path),
            execution_mode=execution_mode,
            allow_manual_steps=allow_manual_steps,
            result_trigger_mode=loaded_manifest.result_trigger_mode if loaded_manifest is not None else "",
        ),
        "ijt-cu-coverage-report",
    )


def pytest_runtest_setup(item):
    """Skip any test whose required conformance units are not in the supported set.

    Reads @pytest.mark.requires_cu(CU.KEY) markers.
    When _SUPPORTED_CUS is None (no manifest and no usable facet catalogue) every test runs — safe default.
    When _SUPPORTED_CUS is an empty frozenset (manifest present but declares nothing) all
    CU-gated tests are skipped — this is the correct behaviour for an explicit empty profile.
    """
    issue = _manifest_review_issue(item.config)
    if issue:
        item.user_properties.extend([("ijt_outcome", "blocked"), ("ijt_reason_code", "manifest_changed")])
        pytest.skip(f"BLOCKED: {issue}")
    if _SUPPORTED_CUS is None:
        return  # no profile loaded → run everything
    for marker_name in ("requires_cu", "requires_dependency_cu"):
        for marker in item.iter_markers(marker_name):
            if any(key in _UNREVIEWED_CUS for key in marker.args):
                item.user_properties.extend([("ijt_outcome", "untested"), ("ijt_reason_code", "cu_unreviewed")])
                pytest.skip("CU declaration is unreviewed. The new test is disabled pending owner review.")

    for marker in item.iter_markers("requires_cu"):
        for cu_key in marker.args:
            if cu_key in _WORKFLOW_EXCLUDED_CUS:
                item.user_properties.append(("ijt_scope_excluded", "true"))
                item.user_properties.append(("ijt_outcome", "untested"))
                pytest.skip(f"CU '{cu_key}' is outside this target workflow's expected result classification")
            if cu_key not in _SUPPORTED_CUS:
                pytest.skip(get_skip_reason(cu_key))
    for marker in item.iter_markers("requires_dependency_cu"):
        for cu_key in marker.args:
            if cu_key in _WORKFLOW_EXCLUDED_CUS:
                item.user_properties.append(("ijt_outcome", "untested"))
                pytest.skip(f"Required dependency CU '{cu_key}' is excluded from this target workflow")
            if cu_key not in _SUPPORTED_CUS:
                pytest.skip(get_skip_reason(cu_key))


# Inline helpers
def _parse_opcua_endpoint(url: str) -> tuple[str, int]:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return parsed.hostname or "localhost", parsed.port or 40451


def _is_port_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    import socket

    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


from helpers.namespaces import (
    ALL_NAMESPACE_URIS,
    BN,
    NS_APP,
    NS_DI,
    NS_IJT_BASE,
    NS_MACH_RESULT,
)
from helpers.node_discovery import (
    browse_folder_instances,
    find_child_by_browse_name,
    find_joining_system,
)

logger = logging.getLogger(__name__)
SERVER_URL = os.environ.get("OPCUA_SERVER_URL", "opc.tcp://localhost:40451")
_OPCUA_TIMEOUT_S = 120  # SimulateJobResult fires many results; 4 s default is too short
_OPCUA_WATCHDOG_INTERVAL_S = 30  # asyncua also uses this as the health-probe deadline.


@pytest.fixture(autouse=True)
def _guard_direct_target_method_calls(monkeypatch, request):
    """Block target state changes that bypass an authorized workflow adapter."""
    if not _target_server_profile_path():
        yield
        return

    from helpers.method_caller import (
        is_target_method_call_authorized,
        is_target_state_changing_method,
    )

    original_call_method = UANode.call_method

    async def guarded_call_method(node, method_id, *args):
        issue = _manifest_review_issue(request.config)
        if issue:
            from helpers.cu_coverage_report import WorkflowEvidenceUnavailable

            raise WorkflowEvidenceUnavailable(issue, "manifest_changed", "blocked", "manifest_integrity")
        if not is_target_method_call_authorized():
            method_node = method_id if isinstance(method_id, UANode) else UANode(node.session, method_id)
            browse_name = await method_node.read_browse_name()
            if is_target_state_changing_method(browse_name.Name):
                pytest.skip(
                    f"{browse_name.Name} is state-changing on a real Target Server "
                    "and must be invoked through an explicitly configured workflow"
                )
        return await original_call_method(node, method_id, *args)

    monkeypatch.setattr(UANode, "call_method", guarded_call_method)
    yield


async def _connect_test_client(client: Client, *, load_type_definitions: bool = False) -> None:
    await _apply_session_connection_security(client)
    await connect_opcua_client(client)
    if load_type_definitions:
        await _load_test_client_type_definitions(client)


def _session_connection_security():
    """Return the ConnectionSecurity declared by the selected SUT manifest, or None.

    The manifest is the only source: a run without OPCUA_TARGET_SERVER_PROFILE
    (the default simulator run) stays anonymous with no message security.
    """
    profile_path = _target_server_profile_path()
    if not profile_path:
        return None
    from helpers.connection_security import connection_security_from_manifest_path

    security = connection_security_from_manifest_path(profile_path)
    return None if security.is_default_anonymous else security


async def _apply_session_connection_security(client: Client) -> None:
    """Apply the manifest's security mode/policy, certificates, and identity.

    Applied to every asyncua client this suite opens. A declared setting that
    cannot be applied fails the session immediately (never silently ignored and
    never downgraded to an anonymous unsecured session).
    """
    security = _session_connection_security()
    if security is None:
        return
    from helpers.connection_security import ConnectionSecurityError, apply_connection_security

    try:
        await apply_connection_security(client, security, prompt=_credential_prompt())
    except ConnectionSecurityError as exc:
        pytest.fail(str(exc))


def _credential_prompt():
    """Return the interactive credential prompt only when prompting is allowed.

    Guided runs (``--interactive-prompts``) may ask the operator; automated runs
    must fail with a clear configuration error instead of blocking on stdin.
    """
    if os.environ.get("OPCUA_TARGET_INTERACTIVE_PROMPTS", "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return None
    from helpers.connection_security import default_credential_prompt

    def prompt(config):
        key = (config.endpoint or "", config.username or "")
        credentials = _PROMPTED_CREDENTIAL_CACHE.get(key)
        if credentials is None:
            capture_manager = _CAPTURE_MANAGER
            if capture_manager is not None:
                capture_manager.suspend_global_capture(in_=True)
            try:
                credentials = default_credential_prompt(config)
            finally:
                if capture_manager is not None:
                    capture_manager.resume_global_capture()
            _PROMPTED_CREDENTIAL_CACHE[key] = credentials
        return credentials

    return prompt


def _stop_after_manual_trigger(request, outcome, *, fail_active_test: bool = True) -> None:
    reason_code = outcome.reason_code or "manual_trigger_incomplete"
    detail = outcome.skip_reason or "No correlated result was confirmed."
    request.session.shouldstop = f"Manual trigger stopped after the active test ({reason_code})."
    if not fail_active_test:
        properties = {
            "ijt_outcome": "environment",
            "ijt_reason_code": reason_code,
            "ijt_workflow": "manual_trigger",
            "ijt_canonical_outcome": "inconclusive",
        }
        existing = dict(request.node.user_properties)
        existing.update(properties)
        request.node.user_properties[:] = list(existing.items())
        return

    from helpers.cu_coverage_report import WorkflowEvidenceUnavailable

    raise WorkflowEvidenceUnavailable(detail, reason_code, "inconclusive", "manual_trigger")


async def _disconnect_test_client(client: Client | None) -> None:
    await disconnect_opcua_client(client)


async def _load_test_client_type_definitions(client: Client) -> None:
    await load_shared_ijt_type_definitions(client)


# ─── Early connection check ───────────────────────────────────────────────────
def pytest_sessionstart(session) -> None:
    """
    Runs before test collection.  Does a fast TCP probe and prints a prominent
    warning if the OPC UA server is not reachable so the developer knows what to
    do before any fixture error is reported.
    """
    _server_url = os.environ.get("OPCUA_SERVER_URL", "opc.tcp://localhost:40451")
    host, port = _parse_opcua_endpoint(_server_url)
    reachable = _is_port_reachable(host, port, timeout=2.0)
    if not reachable:
        border = "=" * 70
        exe = "OPC_UA_Servers/Release2/OPC_UA_IJT_Server_Simulator/opcua_ijt_demo_application.exe"
        msg = "\n".join(
            [
                "",
                border,
                "  OPC UA SERVER NOT DETECTED",
                border,
                f"  Cannot reach: opc.tcp://{host}:{port}",
                "",
                "  Start the server (auto-launch attempted if OPCUA_SIMULATOR_EXE is set):",
                f"    {exe}",
                "",
                "  Or set env vars:",
                "    OPCUA_SIMULATOR_EXE=<path>   enable auto-launch on test start",
                "    OPCUA_SERVER_URL=opc.tcp://host:port   custom endpoint",
                "",
                "  All tests require a live server and will FAIL if unreachable.",
                border,
                "",
            ]
        )
        logger.warning(msg)


# ─── Server lifecycle ─────────────────────────────────────────────────────────
@pytest.fixture(scope="session")
def managed_server():
    """
    Ensure the OPC UA server is running before any test executes.
    Attempts to reuse an already-running server; falls back to launching the
    simulator executable. Skips the entire session if unavailable.
    """
    from helpers.server_manager import ServerManager

    host, port = _parse_opcua_endpoint(SERVER_URL)
    manager = ServerManager(host=host, port=port)
    available = manager.ensure_running()
    if not available:
        pytest.fail("OPC UA server did not start. Start the server manually or set OPCUA_SIMULATOR_EXE env var.")
    yield manager
    manager.teardown()


# ─── Session-scoped shared client ────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def session_client(managed_server):
    """
    Session-scoped asyncua Client for read-only structure and discovery tests.
    Connected once and reused for the entire test session.  Do NOT use this
    client for method calls or subscription tests (use opcua_client /
    subscription_client instead).
    """
    client = Client(SERVER_URL, timeout=_OPCUA_TIMEOUT_S, watchdog_intervall=_OPCUA_WATCHDOG_INTERVAL_S)
    try:
        await _connect_test_client(client, load_type_definitions=True)
    except Exception as exc:
        pytest.fail(f"Could not connect to OPC UA server at {SERVER_URL}: {exc}")
    yield client
    try:
        await _disconnect_test_client(client)
    except Exception as exc:
        logger.debug("session_client disconnect failed (ignored): %s", exc)


# ─── Namespace indices ────────────────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def ns_indices(session_client) -> dict:
    """
    Dict mapping each namespace URI to its runtime namespace index.
    Resolved once per session.  Value is None for any namespace not registered
    on the server.  Fixtures for required namespaces call pytest.fail() when None;
    fixtures for optional/vendor namespaces call pytest.skip() when None.
    """
    indices: dict = {}
    for uri in ALL_NAMESPACE_URIS:
        try:
            indices[uri] = await session_client.get_namespace_index(uri)
        except Exception:
            indices[uri] = None
    return indices


# ─── JoiningSystem discovery ─────────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def joining_system(session_client, ns_indices):
    """
    JoiningSystem node discovered by HasTypeDefinition = JoiningSystemType.
    The system's browse name is implementation-defined and is never used
    for discovery.  Fails if the node cannot be found — required per IJT spec.
    """
    js = await find_joining_system(session_client)
    if js is None:
        pytest.fail("JoiningSystem node not found in address space (by type definition) — required per IJT spec")
    return js


# ─── AddIn nodes on JoiningSystem ────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def asset_management(joining_system, ns_indices):
    """AssetManagement AddIn node on the JoiningSystem (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.fail("IJT Base namespace not registered — required for IJT conformance")
    node = await find_child_by_browse_name(joining_system, BN.ASSET_MANAGEMENT, ns_ijt)
    if node is None:
        pytest.fail("AssetManagement node not found on JoiningSystem — required per IJT spec")
    return node


@pytest_asyncio.fixture(scope="session")
async def assets_folder(asset_management, ns_indices):
    """Assets folder node inside AssetManagement (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.fail("IJT Base namespace not registered — required for IJT conformance")
    node = await find_child_by_browse_name(asset_management, BN.ASSETS, ns_ijt)
    if node is None:
        pytest.fail("Assets folder not found inside AssetManagement — required per IJT spec")
    return node


@pytest_asyncio.fixture(scope="session")
async def result_management(joining_system, ns_indices):
    """ResultManagement AddIn node on the JoiningSystem (Machinery/Result ns)."""
    ns_mr = ns_indices.get(NS_MACH_RESULT)
    if ns_mr is None:
        pytest.fail("Machinery/Result namespace not registered — required for IJT conformance")
    node = await find_child_by_browse_name(joining_system, BN.RESULT_MANAGEMENT, ns_mr)
    if node is None:
        pytest.fail("ResultManagement node not found on JoiningSystem — required per IJT spec")
    return node


@pytest_asyncio.fixture(scope="session")
async def joining_process_management(joining_system, ns_indices):
    """JoiningProcessManagement AddIn node on the JoiningSystem (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.fail("IJT Base namespace not registered — required for IJT conformance")
    node = await find_child_by_browse_name(joining_system, BN.JOINING_PROCESS_MANAGEMENT, ns_ijt)
    if node is None:
        pytest.fail("JoiningProcessManagement node not found on JoiningSystem — required per IJT spec")
    return node


@pytest_asyncio.fixture(scope="session")
async def joint_management(joining_system, ns_indices):
    """JointManagement AddIn node on the JoiningSystem (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.fail("IJT Base namespace not registered — required for IJT conformance")
    node = await find_child_by_browse_name(joining_system, BN.JOINT_MANAGEMENT, ns_ijt)
    if node is None:
        pytest.fail("JointManagement node not found on JoiningSystem — required per IJT spec")
    return node


@pytest_asyncio.fixture(scope="session")
async def simulations_node(joining_system, ns_indices):
    """Simulations folder node on the JoiningSystem (App ns)."""
    ns_app = ns_indices.get(NS_APP)
    if ns_app is None:
        pytest.skip("App namespace not registered — simulator not available")
    node = await find_child_by_browse_name(joining_system, BN.SIMULATIONS, ns_app)
    if node is None:
        pytest.skip("Simulations node not found on JoiningSystem")
    return node


@pytest_asyncio.fixture(scope="session")
async def simulate_results_folder(simulations_node, ns_indices):
    """SimulateResults folder under Simulations (App ns)."""
    ns_app = ns_indices.get(NS_APP)
    if ns_app is None:
        pytest.skip("App namespace not registered — simulator not available")
    node = await find_child_by_browse_name(simulations_node, BN.SIMULATE_RESULTS_FOLDER, ns_app)
    if node is None:
        pytest.skip("SimulateResults folder not found under Simulations")
    return node


@pytest_asyncio.fixture(scope="session")
async def simulate_events_folder(simulations_node, ns_indices):
    """SimulateEventsAndConditions folder under Simulations (App ns)."""
    ns_app = ns_indices.get(NS_APP)
    if ns_app is None:
        pytest.skip("App namespace not registered — simulator not available")
    node = await find_child_by_browse_name(simulations_node, BN.SIMULATE_EVENTS_AND_CONDITIONS, ns_app)
    if node is None:
        pytest.skip("SimulateEventsAndConditions folder not found under Simulations")
    return node


# ─── OPC UA Server node ───────────────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def server_node(session_client):
    """OPC UA OPC UA Server node — root for event subscriptions."""
    return session_client.nodes.server


# ─── Asset folder nodes ───────────────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def controllers_folder(assets_folder, ns_indices):
    """Controllers asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.CONTROLLERS, ns_ijt)
    if node is None:
        pytest.skip("Controllers folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def tools_folder(assets_folder, ns_indices):
    """Tools asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.TOOLS, ns_ijt)
    if node is None:
        pytest.skip("Tools folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def batteries_folder(assets_folder, ns_indices):
    """Batteries asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.BATTERIES, ns_ijt)
    if node is None:
        pytest.skip("Batteries folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def servos_folder(assets_folder, ns_indices):
    """Servos asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.SERVOS, ns_ijt)
    if node is None:
        pytest.skip("Servos folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def sensors_folder(assets_folder, ns_indices):
    """Sensors asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.SENSORS, ns_ijt)
    if node is None:
        pytest.skip("Sensors folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def power_supplies_folder(assets_folder, ns_indices):
    """PowerSupplies asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.POWER_SUPPLIES, ns_ijt)
    if node is None:
        pytest.skip("PowerSupplies folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def cables_folder(assets_folder, ns_indices):
    """Cables asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.CABLES, ns_ijt)
    if node is None:
        pytest.skip("Cables folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def feeders_folder(assets_folder, ns_indices):
    """Feeders asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.FEEDERS, ns_ijt)
    if node is None:
        pytest.skip("Feeders folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def memory_devices_folder(assets_folder, ns_indices):
    """MemoryDevices asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.MEMORY_DEVICES, ns_ijt)
    if node is None:
        pytest.skip("MemoryDevices folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def accessories_folder(assets_folder, ns_indices):
    """Accessories asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.ACCESSORIES, ns_ijt)
    if node is None:
        pytest.skip("Accessories folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def sub_components_folder(assets_folder, ns_indices):
    """SubComponents asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.SUB_COMPONENTS, ns_ijt)
    if node is None:
        pytest.skip("SubComponents folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def software_components_folder(assets_folder, ns_indices):
    """SoftwareComponents asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.SOFTWARE_COMPONENTS, ns_ijt)
    if node is None:
        pytest.skip("SoftwareComponents folder not found in Assets")
    return node


@pytest_asyncio.fixture(scope="session")
async def virtual_stations_folder(assets_folder, ns_indices):
    """VirtualStations asset folder node (IJT Base ns)."""
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered")
    node = await find_child_by_browse_name(assets_folder, BN.VIRTUAL_STATIONS, ns_ijt)
    if node is None:
        pytest.skip("VirtualStations folder not found in Assets")
    return node


# ─── Pre-browsed asset instance collections ──────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def controllers_instances(controllers_folder):
    """
    List of (browse_name_str, Node) for all controller instances.
    Skips if the Controllers folder has no children.
    """
    instances = await browse_folder_instances(controllers_folder)
    if not instances:
        pytest.skip("No controller instances found in Controllers folder")
    return instances


@pytest_asyncio.fixture(scope="session")
async def tools_instances(tools_folder):
    """
    List of (browse_name_str, Node) for all tool instances.
    Skips if the Tools folder has no children.
    """
    instances = await browse_folder_instances(tools_folder)
    if not instances:
        pytest.skip("No tool instances found in Tools folder")
    return instances


# ─── Per-module and per-test clients ─────────────────────────────────────────
@pytest_asyncio.fixture(scope="module")
async def opcua_client(session_client):
    """
    Module-scoped asyncua Client for method call and state-changing tests.
    One connection is shared across all tests in a module and torn down after
    the last test in that module.  Tests run sequentially so sharing is safe.

    Module scope instead of function scope cuts CI time dramatically: GitHub
    Actions Windows runners take ~3 s per OPC UA connection handshake, so
    ~400 per-test connections added ~20 minutes.  With ~30 modules the overhead
    drops to under a minute.

    Depends on session_client so that the modern DataTypeDefinition loader has
    already run once before any per-module client connects.

    Use subscription_client (module-scoped) for event subscription tests —
    subscriptions must remain isolated per test to avoid cross-test event noise.
    """
    client = Client(SERVER_URL, timeout=_OPCUA_TIMEOUT_S, watchdog_intervall=_OPCUA_WATCHDOG_INTERVAL_S)
    await _connect_test_client(
        client,
        load_type_definitions=bool(_target_server_profile_path()),
    )
    yield client
    try:
        await _disconnect_test_client(client)
    except Exception as exc:
        logger.debug("opcua_client disconnect failed (ignored): %s", exc)


@pytest_asyncio.fixture(scope="module")
async def _module_subscription_client(session_client):
    """
    Module-scoped asyncua Client dedicated to event subscriptions.
    Kept separate from opcua_client because asyncua cannot safely handle
    concurrent OPC UA calls (method invocations + subscription callbacks)
    on a single client connection.

    Module scope (not function scope) avoids one OPC UA TCP handshake (~3 s on
    GitHub Actions Windows runners) per test.  Subscription isolation is still
    maintained per-test by EventCollector, which subscribes and unsubscribes on
    every call regardless of the underlying connection scope.  Tests remain
    sequential so no cross-test event noise can occur.

    Depends on session_client so that the modern DataTypeDefinition loader has
    already run before any per-module client connects, with no redundant load.
    """
    if _target_server_profile_path():
        yield None
        return

    client = Client(SERVER_URL, timeout=_OPCUA_TIMEOUT_S, watchdog_intervall=_OPCUA_WATCHDOG_INTERVAL_S)
    await _connect_test_client(client)
    yield client
    try:
        await _disconnect_test_client(client)
    except Exception as exc:
        logger.debug("subscription_client disconnect failed (ignored): %s", exc)


@pytest_asyncio.fixture(scope="function")
async def subscription_client(session_client, _module_subscription_client):
    """Use isolated subscription connections for real targets.

    Some controllers become unstable when many short-lived subscriptions are
    repeatedly created and deleted on one long-lived connection. The simulator
    retains the faster module-scoped connection.
    """
    if not _target_server_profile_path():
        assert _module_subscription_client is not None
        yield _module_subscription_client
        return

    client = Client(SERVER_URL, timeout=_OPCUA_TIMEOUT_S, watchdog_intervall=_OPCUA_WATCHDOG_INTERVAL_S)
    await _connect_test_client(client, load_type_definitions=True)
    yield client
    try:
        await _disconnect_test_client(client)
    except Exception as exc:
        logger.debug("isolated subscription_client disconnect failed (ignored): %s", exc)


# ─── Trigger fixtures (function-scoped, use module-scoped opcua_client) ──────
def _target_server_profile_path() -> str:
    """Return the optional Target Server CU profile path for live runner mode."""
    return os.environ.get("OPCUA_TARGET_SERVER_PROFILE", "")


def _load_target_server_profile_with_runtime_overrides(profile_path: str):
    """Load a SUT manifest and reproduce installation overrides in the pytest process."""
    from dataclasses import replace

    from helpers.sut_manifest import load_sut_manifest

    path = Path(profile_path)
    reviewed = os.environ.get("OPCUA_TARGET_MANIFEST_SHA256")
    issue = manifest_change_reason(path, reviewed)
    if issue:
        pytest.skip(f"BLOCKED: {issue}")
    profile = load_sut_manifest(path).to_execution_profile()
    issue = manifest_change_reason(path, reviewed)
    if issue:
        pytest.skip(f"BLOCKED: {issue}")
    tool_piu = os.environ.get("OPCUA_TOOL_PRODUCT_INSTANCE_URI", "")
    process_id = os.environ.get("OPCUA_JOINING_PROCESS_ID", "")
    process_origin_id = os.environ.get("OPCUA_JOINING_PROCESS_ORIGIN_ID", "")
    if tool_piu:
        tool = replace(profile.selection.tool, policy="exact_match", product_instance_uri=tool_piu)
        profile = replace(profile, selection=replace(profile.selection, tool=tool))
    if process_id or process_origin_id:
        process = replace(
            profile.selection.joining_process,
            policy="exact_match" if process_id else profile.selection.joining_process.policy,
            joining_process_id=process_id or profile.selection.joining_process.joining_process_id,
            joining_process_origin_id=(
                process_origin_id or profile.selection.joining_process.joining_process_origin_id
            ),
        )
        profile = replace(profile, selection=replace(profile.selection, joining_process=process))

    updated_jps = dict(profile.selection.joining_processes)
    for prefix in ("job", "batch", "single", "sync", "stitching", "intervention"):
        env_id = os.environ.get(f"OPCUA_{prefix.upper()}_JOINING_PROCESS_ID", "")
        env_origin = os.environ.get(f"OPCUA_{prefix.upper()}_JOINING_PROCESS_ORIGIN_ID", "")
        if env_id or env_origin:
            base_jp = updated_jps.get(prefix, profile.selection.joining_process)
            updated_jps[prefix] = replace(
                base_jp,
                policy="exact_match" if env_id else base_jp.policy,
                joining_process_id=env_id or base_jp.joining_process_id,
                joining_process_origin_id=env_origin or base_jp.joining_process_origin_id,
            )
    if updated_jps != profile.selection.joining_processes:
        profile = replace(profile, selection=replace(profile.selection, joining_processes=updated_jps))

    return profile


def _target_server_mode_allows_waiting() -> bool:
    """Return True when the Target Server runner is in guided/manual mode."""
    return os.environ.get("OPCUA_TARGET_SERVER_MODE", "").lower() == "guided"


async def _find_simulation_child(joining_system, ns_app: int | None, child_name: str):
    """Find a simulator child folder without invoking another async fixture."""
    from helpers.trigger import find_simulation_child

    return await find_simulation_child(joining_system, ns_app, child_name)


@pytest_asyncio.fixture(scope="function")
async def result_trigger(request, opcua_client, subscription_client, joining_system, ns_indices):
    """
    Function-scoped ResultTrigger.
    Returns SimulatorResultTrigger when the simulator's SimulateResults folder is available.
    Returns ExternalResultTrigger (no-op, causes test to skip) when running against a real
    server that does not expose simulator methods.
    Target Server runs can override this by setting OPCUA_TARGET_SERVER_PROFILE.
    Implementers can also override this by setting OPCUA_TRIGGER_CLASS env var.
    """
    ns_app = ns_indices.get(NS_APP)
    target_profile_path = _target_server_profile_path()
    if target_profile_path:
        from helpers.target_server_triggers import build_target_server_result_trigger

        profile = _load_target_server_profile_with_runtime_overrides(target_profile_path)
        return await build_target_server_result_trigger(
            opcua_client,
            joining_system,
            ns_app,
            profile,
            ns_ijt=ns_indices.get(NS_IJT_BASE),
            ns_di=ns_indices.get(NS_DI),
            subscription_client=subscription_client,
            allow_waiting=_target_server_mode_allows_waiting(),
            manual_stop_callback=lambda outcome, fail_active_test: _stop_after_manual_trigger(
                request, outcome, fail_active_test=fail_active_test
            ),
        )

    from helpers.trigger import make_result_trigger

    simulate_results_folder = await _find_simulation_child(joining_system, ns_app, BN.SIMULATE_RESULTS_FOLDER)
    trigger = make_result_trigger(opcua_client, simulate_results_folder, ns_app)
    # Allow implementers to inject their own trigger implementation.
    trigger_class_path = os.environ.get("OPCUA_TRIGGER_CLASS")
    if trigger_class_path:
        try:
            module_path, class_name = trigger_class_path.rsplit(".", 1)
            import importlib

            module = importlib.import_module(module_path)
            cls = getattr(module, class_name)
            trigger = cls(opcua_client, simulate_results_folder, ns_app)
            logger.info("Using custom trigger class: %s", trigger_class_path)
        except Exception as exc:
            logger.warning(
                "Failed to load OPCUA_TRIGGER_CLASS='%s': %s — falling back to default",
                trigger_class_path,
                exc,
            )
    return trigger


@pytest_asyncio.fixture(scope="function")
async def event_trigger(opcua_client, joining_system, ns_indices, subscription_client):
    """
    Function-scoped EventTrigger.
    Returns SimulatorEventTrigger when the simulator's SimulateEventsAndConditions folder is available.
    Returns ExternalEventTrigger (no-op, causes test to skip) otherwise.
    Target Server runs can override this by setting OPCUA_TARGET_SERVER_PROFILE.
    """
    target_profile_path = _target_server_profile_path()
    if target_profile_path:
        from helpers.target_server_triggers import build_target_server_event_trigger

        profile = _load_target_server_profile_with_runtime_overrides(target_profile_path)
        return await build_target_server_event_trigger(
            opcua_client,
            joining_system,
            ns_indices.get(NS_APP),
            profile,
            ns_ijt=ns_indices.get(NS_IJT_BASE),
            ns_di=ns_indices.get(NS_DI),
            allow_waiting=_target_server_mode_allows_waiting(),
            subscription_client=subscription_client,
        )

    from helpers.trigger import make_event_trigger

    ns_app = ns_indices.get(NS_APP)
    simulate_events_folder = await _find_simulation_child(joining_system, ns_app, BN.SIMULATE_EVENTS_AND_CONDITIONS)
    return make_event_trigger(opcua_client, simulate_events_folder, ns_app)


# ─── Virtual stations instances ───────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def virtual_stations_instances(virtual_stations_folder):
    """List of (browse_name_str, Node) for all virtual station instances. Skips if empty."""
    instances = await browse_folder_instances(virtual_stations_folder)
    if not instances:
        pytest.skip("No virtual station instances found in VirtualStations folder")
    return instances


def _sessionfinish_cleanup(session: object) -> None:
    """Best-effort cleanup — called by pytest_sessionfinish inside a try/except."""
    if os.environ.get("IJT_ISOLATED_RUN_TMP") or _deletes_disabled():
        return
    _project_root = Path(__file__).resolve().parent

    # Remove __pycache__ dirs.  os.walk is used instead of rglob so that
    # ACL-locked directories (e.g. tmp/pytest_session_* owned by another user)
    # are safely skipped via onerror rather than raising PermissionError.
    # "tmp" is pruned from the walk so we never attempt to traverse it at all.
    _skip_dirs = {".venv", "venv", "node_modules", "test-results", ".git", "tmp"}
    for _dirpath, _dirnames, _ in os.walk(_project_root, onerror=lambda _e: None):
        _dirnames[:] = [d for d in _dirnames if d not in _skip_dirs]
        if "__pycache__" in _dirnames:
            shutil.rmtree(Path(_dirpath) / "__pycache__", ignore_errors=True)
            _dirnames.remove("__pycache__")

    # Identify the active basetemp so we don't race with pytest's own cleanup.
    _active_basetemp: Path | None = None
    with contextlib.suppress(AttributeError, OSError):
        _bt = getattr(getattr(session, "config", None), "option", None)
        if _bt is not None:
            _bt = getattr(_bt, "basetemp", None)
        if _bt:
            _active_basetemp = Path(_bt).resolve()

    # Remove legacy shared basetemp directories and tool caches. Process-specific
    # pytest directories can belong to nested or concurrent sessions.
    _tmp_root = _project_root / "tmp"
    if _tmp_root.exists():
        _managed = {"pytest", "pytest_tmp", "ruff-cache", "mypy-cache", "pip-audit-cache"}
        for child in list(_tmp_root.iterdir()):
            try:
                if _active_basetemp is not None and child.resolve() == _active_basetemp:
                    continue  # pytest still owns this dir — leave it for next-run cleanup
            except (AttributeError, OSError):
                # Cannot resolve path — skip pytest-named children conservatively
                if child.name.startswith("pytest"):
                    continue
            if child.name in _managed:
                shutil.rmtree(child, ignore_errors=True)
        # Remove tmp/ itself if now empty (gitignored — safe to delete)
        with contextlib.suppress(OSError):
            _tmp_root.rmdir()


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """Remove __pycache__ dirs, tool caches, and stale pytest basetemp after every session.

    The currently active basetemp (session.config.option.basetemp) is intentionally
    skipped — pytest manages its own session dir and still holds Windows file handles
    at this point.  Only stale dirs from prior interrupted runs and tool caches are
    removed.  run_all_tests.py calls _cleanup_caches() independently (which covers the
    active basetemp at the start of the next run), so this hook is harmless when both
    run together.

    All cleanup is wrapped in a bare except so that filesystem errors (e.g. ACL-locked
    dirs left by a different OS user / sandbox) never cause pytest to exit non-zero.
    """
    try:
        _sessionfinish_cleanup(session)
    except Exception:  # noqa: BLE001
        return  # Best-effort cleanup — errors must never affect the test session exit code


def pytest_unconfigure(config: object) -> None:
    """Remove only this process's basetemp after pytest plugins release it."""
    global _CAPTURE_MANAGER  # noqa: PLW0603  # pylint: disable=global-statement

    _PROMPTED_CREDENTIAL_CACHE.clear()
    _CAPTURE_MANAGER = None
    stash = getattr(config, "stash", {})
    snapshot = stash.get(_MANIFEST_REVIEW, None)
    if snapshot is not None:
        _, digest, owned = snapshot
        if owned and os.environ.get("OPCUA_TARGET_MANIFEST_SHA256") == digest:
            os.environ.pop("OPCUA_TARGET_MANIFEST_SHA256")
        stash[_MANIFEST_REVIEW] = None
    if _deletes_disabled():
        return
    try:
        option = getattr(config, "option")
        basetemp = Path(getattr(option, "basetemp")).resolve()
        tmp_root = (Path(__file__).resolve().parent / "tmp").resolve()
        if basetemp.parent == tmp_root and basetemp.name == f"pytest_session_{os.getpid()}":
            shutil.rmtree(basetemp, ignore_errors=True)
            with contextlib.suppress(OSError):
                tmp_root.rmdir()
    except (AttributeError, OSError, TypeError):
        return
