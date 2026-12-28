# IJT Web Client — Developer Reference

User setup and commands are in the [README](../README.md). Pip deployment and
source reuse are in the [shared integration guide](../../../../docs/PYTHON_CLIENT_INTEGRATION.md).
This document describes contributor architecture and test rules.

---

## Project Identity

| Item | Value |
|------|-------|
| **Location** | `OPC_UA_Clients/Release2/IJT_Web_Client/` |
| **Purpose** | Reference OPC UA IJT client: Python WebSocket backend + Node.js browser frontend |
| **Stack** | Python 3.14+, asyncua 2.2.0 (locked in `uv.lock`), Node.js 24.15+, Vite/Vitest, ESLint |
| **OPC UA Spec** | OPC UA for Industrial Joining Technologies (IJT) |
| **Docker** | Standalone container healthy on HTTP:3000 + WS:8001; root Phase 2 isolates Docker smoke on HTTP:3008 + WS:8011 (non-root `appuser`) |

---

## Project Root File Map

```
IJT_Web_Client/
├── index.html              # Browser entry point — loads src/javascripts/ijt-support/ijt-support.mjs
├── index.py                # Python WebSocket backend (asyncio + websockets, default port 8001)
├── config.js               # Browser runtime WS config (window.__IJT_RUNTIME__ / query params)
├── run_all_tests.py        # PRIMARY TEST RUNNER — one command for everything
├── pyproject.toml          # PEP 621 metadata, tool configs, and [dependency-groups] dev
├── uv.lock                 # Pinned deterministic lockfile for runtime + dev dependencies
├── package.json            # Node deps + scripts (lint, test:unit:js, start)
├── Dockerfile              # FROM nikolaik/python-nodejs:python3.14-nodejs24; CMD setup_project.py
├── docker-compose.yml      # Bind-mounted development stack
├── docker-compose.smoke.yml # Immutable production-image smoke stack
├── Makefile                # make setup|test|lint|docker|clean
├── .env / .env.example     # OPCUA_TEST_ENDPOINT, WS_PORT, etc.
│
├── scripts/                # All helper scripts
│   ├── test_live_ops.py    # Standalone live OPC UA smoke test (asyncio.run)
│   ├── run_docker_tests.py # Docker smoke + build + compose tests
│   ├── run_cross_client_regression.py  # cross-client regression runner
│   ├── run_regression.py   # WS regression test runner
│   ├── bootstrap_wsl.sh    # WSL Ubuntu dependency installer
│   ├── venv_bootstrap.py   # Venv utilities
│   └── _browse_methods.py  # OPC UA address space debug helper
│
├── src/python/             # Python backend modules
│   ├── connection.py       # OPC UA connection with asyncio.wait_for timeouts
│   ├── event_handler.py    # Event subscription (subscribes on Server node, no custom filters)
│   ├── result_event_handler.py  # Tightening result WebSocket relay
│   ├── ijt_interface.py    # OPC UA method calls
│   ├── call_structure.py   # Method call builder
│   ├── serialize_data.py   # OPC UA → JSON serialisation
│   ├── network_utils.py    # endpoint_reachable(), parse_endpoint_host_port()
│   └── utils.py            # Shared helpers
│
├── src/resources/
│   ├── connectionpoints.default.json  # Committed shared default endpoint list
│   ├── settings.default.json          # Committed shared default UI/method settings
│   ├── connectionpoints.json          # Local runtime file, generated and gitignored
│   └── settings.json                  # Local runtime file, generated and gitignored
│
├── src/javascripts/
│   ├── ijt-support/        # Core client library (see docs/guides/ijt-support-guide.md)
│   │   ├── ijt-support.mjs         # Barrel export
│   │   ├── connection/             # WebSocketManager, ConnectionManager, SocketHandler
│   │   ├── models/                 # ModelManager, IJTBaseModel, domain models
│   │   ├── results/                # ResultManager
│   │   ├── events/                 # EventManager (Queue maxSize=500)
│   │   ├── methods/                # MethodManager
│   │   ├── assets/                 # AssetManager
│   │   ├── entity-cache/           # EntityManager
│   │   ├── joints/                 # JointManager
│   │   └── settings/               # App config helpers
│   └── views/              # UI screens (see docs/guides/views-guide.md)
│       ├── servers/
│       ├── tab-setup/
│       ├── methods/
│       ├── trace/ events/ standard-demo/ complex-result/
│       ├── assets/ entities/ joints/
│       ├── envelope/       # Optional private submodule; loads only for authorized developers
│       └── graphic-support/  # TabGenerator, BasicScreen base
│
├── tests/
│   ├── conftest.py                 # Shared fixtures (OPC UA client, event loop, sys.path)
│   ├── python/
│   │   ├── unit/                   # Pure unit tests — no server needed
│   │   │   ├── test_call_structure.py
│   │   │   ├── test_ijt_interface.py
│   │   │   ├── test_serialize_data.py
│   │   │   ├── test_web_event_handler.py
│   │   │   ├── test_web_result_event_handler.py
│   │   │   ├── test_shared_python_module_contracts.py
│   │   │   └── test_serialization_and_filters.py
│   │   ├── integration/            # Needs WS backend (marker: integration)
│   │   │   ├── test_opcua_integration.py
│   │   │   ├── test_shared_client_contract.py
│   │   │   └── test_index_handler.py
│   │   └── live/                   # Needs OPC UA server; runner injects OPCUA_TEST_ENDPOINT (marker: live)
│   │       ├── test_opcua_methods.py   # Live method and custom-structure coverage
│   │       └── test_opcua_live.py      # Event subscription tests
│   ├── js/unit/                    # Vitest JS unit tests (26 files, 577 tests in the current full JS run)
│   ├── e2e/                        # Playwright E2E specs
│   ├── shared_opcua/               # Shared OPC UA adapters (cross-client contracts)
│   └── legacy/                     # Compatibility test material only
│
├── src/resources/
│   └── css/nodeStyle.css   # Main stylesheet (referenced by index.html directly)
│
├── docs/
│   ├── skills/                    # task-specific reference guides
│   │   ├── associated-entities-interpreter.md
│   │   ├── endpointgraphics-tab-adder.md
│   │   └── simulate-single-result-caller.md
│   ├── DEVELOPMENT_GUIDE.md
│
└── .github/workflows/             # CI workflows (at repo root .github/, not here)
```

---

## Test Commands

Run from the client directory with Python 3.14+ and Node.js 24.15+. Scripts prepare
uv automatically in isolated `.state/tools/` environments when needed.
The runner installs a frozen runtime/development export from this client's
`uv.lock` into `.venv_test` (local CI mode: `.venv_ci`). Setup uses `.venv` for
runtime. Edit `pyproject.toml` and run `uv lock` to update dependencies.

```bash
# Full suite — OPC UA server auto-launched if needed
python run_all_tests.py

# Python unit tests only (no server)
python run_all_tests.py --phase1-python

# JS unit only (vitest.config.mjs: 15s timeout, worker cap half-cores/max 8)
npx vitest run
# Under root parallel Phase 1a, root sets IJT_VITEST_MAX_WORKERS (cpu/4, max 8)

# ESLint
npx eslint src/javascripts config.js --config eslint.config.mjs --max-warnings 0

# Live OPC UA tests (server must be running at endpoint)
set OPCUA_TEST_ENDPOINT=opc.tcp://localhost:40451
.venv_test\Scripts\python.exe -m pytest tests/python/live/test_opcua_methods.py tests/python/live/test_opcua_live.py --timeout=120 -v

# Docker tests (no live container needed)
python scripts/run_docker_tests.py

# Docker live build+run test
python scripts/run_docker_tests.py --live-docker

# In-image unit (System Tests / CI docker-smoke parity) — NOT host Phase 1
python run_all_tests.py --docker-unit-only

# Production compose smoke only
python run_all_tests.py --docker-smoke-only
```

**Host vs Docker:** Phase 1 Python/JS unit runs on the host Web Client tree and
does **not** see repo-root scripts vendored at `/app/scripts/` in the image.
Use `--docker-unit-only` (or root suite `web-client-docker-unit`) before push
whenever Dockerfile, root `.dockerignore`, or `scripts/` shared helpers change.

For direct pytest commands, prepare the environment with the runner first. Use
`.venv_test\Scripts\python.exe` on Windows or `.venv_test/bin/python` on Linux;
the runner's relaunch does not activate the caller's shell.

## Zero-Escape Testing Tools (run_all_tests.py Phase 1)

All auto-detected — present=run, absent=skip with install hint.
Network-backed advisory tools fail fast: pip-audit uses the PyPI JSON endpoint preflight, local cache, spinner disabled, and short timeouts; Semgrep uses the real `p/default` rules endpoint. Network/TLS/timeout outcomes are advisory skips, but fixable `pip-audit` CVEs fail the Python check and advisory-only CVEs pass with an explicit note. `mypy` scans explicit Python source roots instead of `.` so runner temp/state directories cannot break local checks on Windows.
Runner-managed and Dockerfile `npm install` / `npm ci` commands use `--no-audit --no-fund`, disable the npm update notifier, and keep direct runner npm subprocesses on project `tmp/npm-cache` so repeated local/CI logs stay readable; JS CVEs are still checked by the separate explicit `npm audit` step.
Pyright resolves application imports through `src/` and shared readiness imports through the repository `scripts/` directory. Console and Test Clients use the same shared-script path contract. Missing-import findings caused by incomplete type-checker paths are configuration defects, not acceptable advisory noise.

| Tool | What it checks |
|------|---------------|
| `ruff` | Python lint + formatting |
| `mypy` | Static type checking |
| `bandit` | Python security (SAST) |
| `pip-audit` | CVE scan of Python dependencies |
| `semgrep` | Static analysis + security rules |
| `pyright` | Strict type checking (stricter than mypy) |
| `detect-secrets` | Hardcoded secrets/tokens |
| `eslint` | JS lint, including the scoped guard that forbids `Math.random()` in `connection-manager.mjs` and future auth/token/nonce modules |
| `prettier` | JS formatting |
| `npm audit` | CVE scan of JS production runtime dependencies |
| `depcheck` | Unused JS dependencies |
| `hadolint` | Dockerfile lint (pinned binary via `scripts/ensure_hadolint.py`, shared `.hadolint.yaml`; fails on hosted CI hosts) |
| `yamllint` | YAML validation (pinned dev dependency, explicit `-c .yamllint.yml`; fails on hosted CI hosts) |

---

## asyncua Runtime Contract

### Shared session and type loading

Production and live-test clients use the single repository-wide
`scripts/opcua_session_policy.py` module through
`opcua_session_policy_loader.py`. The policy applies the common
600,000 ms session timeout and loads custom types
only with `load_data_type_definitions()`. Do not restore deprecated
`load_type_definitions()` calls or client-specific loader sequences.

Connection state must also come from the shared policy. asyncua 2.x represents
socket and client states as enums: `str(UASocketState.OPEN)` is
`"UASocketState.OPEN"`, not `"open"`. The shared `is_client_connected()` helper
therefore requires an active session (`has_session`) and
`UaClientState.CONNECTED`, comparing enum values rather than enum string
representations. Do not add client-local `protocol.state` string comparisons.
Web and Console connect/cleanup operations are lifecycle-locked; repeated Web
endpoint connects reuse a healthy session, while failed handshakes, type loads,
and subscription-client setup explicitly disconnect partial clients before
references are cleared. A Web endpoint normally owns two sessions (main and
subscription). Browser WebSocket closure cancels in-flight connect/retry work,
and failed or cancelled attempts disconnect both sessions before retrying with
fresh clients. Explicit endpoint termination is cancellation-safe so WebSocket
closure cannot interrupt it between unsubscribe and session disconnect.
Flattened Web Docker images must copy `opcua_session_policy.py`,
`opcua_session_policy_loader.py`, `tool_bootstrap.py`,
and `simulator_extract.py` into `/app/scripts`, plus repo-root `.uv-version` to `/app/.uv-version`
(import-time uv pin for `tool_bootstrap`). Every `COPY scripts/<file>` needs a matching
`!scripts/<file>` line in the ROOT `.dockerignore`, and `!.uv-version` must remain allowlisted
(the only ignore file for this repo-root context — never add a Web Client `.dockerignore`).
Runners load `simulator_extract` only via `tool_bootstrap.import_simulator_extract` (host
soft-skip, Docker hard-fail). The dev `docker-compose.yml` re-mounts
`../../../scripts:/app/scripts:ro` after `.:/app`. Browser requests time out at 75 seconds,
exceeding the Python backend's 60-second operation limit, and timed-out or
disconnected requests are removed from the WebSocket replay queue.

The shared policy verifies numeric Variant and structured ExtensionObject
round trips for generated `AllowSubtypes` fields. Bare numeric values use
asyncua 2.2.0 natively. If structured decoding fails, a minimal behavior-gated
adapter preserves `Annotated` metadata with `include_extras=True`. The policy
fails loudly if an incompatible asyncua build is installed. The exact client
pin and approval matrix are owned by
[Python dependency policy](../../../../docs/DEVELOPMENT.md#shared-python-toolchain-and-asyncua-policy).

The former `_send_request` timeout shim was removed when asyncua stopped using
the affected hard-coded timeout signature.

### `create_subscription()` rejects `max_notif_per_publish` kwarg
**Fix:** Use explicit parameters object:
```python
params = ua.CreateSubscriptionParameters(MaxNotificationsPerPublish=3)
sub = await client.create_subscription(params, handler)
```

### `BadTooManyOperations` on SimulateBulkResults
**Root cause:** Server flag `BULK_RESULTS_IN_PROGRESS` blocks concurrent calls.
**Fix:** Retry loop (5 attempts, 1s sleep) in `test_bulk`:
```python
for attempt in range(5):
    try:
        result = await client.call_method(...)
        break
    except ua.UaStatusCodeError as e:
        if e.code == ua.StatusCodes.BadTooManyOperations and attempt < 4:
            await asyncio.sleep(1.0)
            continue
        raise
```

### `BadNoSubscription` kills subscription during tree traversal
**Root cause:** Hundreds of rapid OPC UA reads trigger server to drop subscription.
**Fix in `tests/python/live/test_opcua_live.py`:** Use direct NodeIds (not tree traversal) + dedicated client per test:
```python
sim_node = client.get_node("ns=1;s=TighteningSystem/Simulations/SimulateResults")
```

---

## Event Subscription Rules

- **Subscribe on the Server node** (`client.get_node(ua.ObjectIds.Server)`), not individual method nodes.
- **Enable all filters by default** — no custom EventFilter needed; the event payload contains the full `ResultDataType` structure.
- `SimulateBulkResults` and `SimulateJobResult` both run in **detached threads** — the method returns `OpcUa_Good` immediately before any events fire. Use `_wait_events` with a quiescence phase (see `_wait_events` in `test_opcua_methods.py`) to ensure all async events are collected before asserting on `events[-1]`.
- `IsSimulated=True` only when Simulate* methods are called. When connecting to a real controller, `IsSimulated=False`.

## Method Call Result Rules

- Invoke methods through the raw OPC UA Call service and normalize its complete
  `CallMethodResult`; do not use `Node.call_method()` in the Web backend.
- Treat service/transport errors separately from per-method status. An
  `Uncertain` or Bad method status may still include valid output arguments,
  input-argument results, and diagnostic information.
- Always preserve server-returned outputs on non-Good statuses. IJT methods use
  those outputs for the domain Status and StatusMessage that explain the failure.
- Keep the browser contract generic: `callStatus`, `statusCode`, `returnValue`,
  `outputArguments`, `inputArgumentResults`, `inputArgumentDiagnosticInfos`, and
  the serialized full result in `rawOutput`.

## Multi-Server Logging Rules

- Keep one configured backend logger (`ijt_log`). Do not add per-server handlers
  or independently configured logger instances.
- Use the cached `endpoint_logger()` adapter for server-specific records. It
  prefixes the immutable OPC UA endpoint while forwarding every record to
  `ijt_log`.
- Prefer endpoint identity over the editable server display name because names
  may be duplicated or changed.

## Joint Management Rules

- **Never hardcode joint IDs in live tests** — `Joint_1` / `Joint_2` are simulator defaults only.
- **Never hardcode the test tool path as the primary ProductInstanceUri source** — browse `AssetManagement/Assets/Tools/*/Identification/ProductInstanceUri` first; simulator string paths are fallback only.
- **Always call `GetJointList(ProductInstanceUri)` first** to get actual joint IDs from the server.
- Joint Demo treats bundled sample `ProductInstanceUri` values as display fallback only; `SelectJoint` and `StartSelectedJoining` require a selected server row, an explicit non-sample Settings value, or a server-detected URI before sending a method call.
- Joint Demo prefers server-discovered `GetJointList` IDs for its two buttons and falls back to Settings only when discovery is unavailable.
- Extract `JointId` from returned objects: `getattr(joint, "JointId", None) or getattr(joint, "Id", None)`.
- `GetJoint(ProductInstanceUri, JointId)` returns Uncertain/error for non-existent IDs (acceptable — just catch).
- IJT Console Client live tests also discover IDs via `GetJointList`; manual CLI calls may still pass `--joint-id` explicitly.

---

## Docker Configuration

### Key Facts
- Base image: `nikolaik/python-nodejs:python3.14-nodejs24`
- Runs as **non-root `appuser`** (uid/gid 1001)
- Runtime packages installed from `uv.lock` into `/opt/ijt_venv` with `uv sync --locked --no-dev`
- `UV_PROJECT_ENVIRONMENT=/opt/ijt_venv` and `PATH` select that environment; `appuser` owns it
- Either `IS_DOCKER=true` or `GITHUB_ACTIONS=true` marks the supplied Python as pre-isolated
- Docker mode takes precedence over WSL detection, including Docker Desktop environments that expose Microsoft kernel markers
- `IJT_OPCUA_HOST_REWRITE=true` is a separate opt-in for Docker Compose flows
  where a container must reach an OPC UA simulator running on the host
- Production images omit developer-only npm packages; setup skips ESLint and neostandard version probes when `NODE_ENV=production`

### Local Docker runner (`--docker-only` / `--docker-unit-only` / `--docker-smoke-only`)
- `--docker-unit-only` builds `--target test` and runs in-image pytest + vitest
  (System Tests / CI parity). `--docker-smoke-only` is production compose
  readiness only. `--docker-only` runs both.
- `docker build` uses BuildKit's automatic local layer cache. Never add a bare
  `--cache-from ijt_web_client:latest`: BuildKit interprets it as a registry
  cache and may contact Docker Hub even when the image exists locally.
- `docker-compose.smoke.yml` has no build section, bind mount, dependency
  installation, or command override. Local and CI smoke checks therefore
  validate exactly the immutable production image built by the preceding step.
- `docker compose up` uses `--no-build` so smoke validation cannot silently
  rebuild or substitute the image.
- `_find_free_port()` detects host-port conflicts before compose up; if the configured port is already held by a parallel test suite, an alternative port is selected automatically.

### Venv Skip Pattern (in `setup_project.py` at project root)
```python
IS_DOCKER = os.getenv("IS_DOCKER") == "true"
IS_GITHUB_ACTIONS = os.getenv("GITHUB_ACTIONS") == "true"
_ENV_IS_PRE_ISOLATED = IS_DOCKER or IS_GITHUB_ACTIONS


def _get_python_path():
    if _ENV_IS_PRE_ISOLATED:
        return Path(sys.executable)  # environment-provided isolated Python
    return VENV_DIR / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")


# In _is_runtime_ready():
venv_ok = True if _ENV_IS_PRE_ISOLATED else VENV_DIR.exists()

# In main setup flow:
if not _ENV_IS_PRE_ISOLATED:
    _create_virtualenv(latest_cmd)
```

Local `run_all_tests.py --ci-mode` uses `.venv_ci`. It must not fall back to the
developer's global Python.

### Ports
- HTTP frontend: 3000
- WebSocket backend: 8001

---

## Python Import Pattern (after scripts/ move)

Any file in `scripts/` that imports from `src/python/` must add project root to `sys.path`:
```python
from pathlib import Path
import sys

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from python.network_utils import endpoint_reachable, parse_endpoint_host_port
```
Same pattern applies to test files outside the package root.

---

## CI/CD Workflow

**File:** `.github/workflows/ci.yml` (blocking) / `.github/workflows/integration.yml` (non-blocking extended)

| Step | Command |
|------|---------|
| Python unit | `python -m pytest tests/python/unit/` |
| Python integration | `python -m pytest tests/python/integration -m integration` |
| Python live (needs server) | `python -m pytest tests/python/live -m live` |
| JS unit | `npm run test:unit:js` |

Repository-checkout hygiene tests are marked `checkout_hygiene`. They run in
normal checkout CI but are excluded from the Docker unit job because the Docker
test image intentionally contains the Web Client project without the repository
root `.git` metadata and root-level files.
| Action versions | `actions/checkout@v6`, `setup-python@v6`, `setup-node@v6` (all current) |
| Python version | `3.14` (stable in actions manifest) |
| asyncua | exact-pinned to released `2.2.0` in `pyproject.toml` / `uv.lock`, keeping Web/Test/Console/Performance aligned and revalidating method calls, structures, subscriptions, timing, and type loading on each bump |

---

## JS Architecture Key Points

### WebSocket Protocol (Python ↔ Browser)
Commands sent as JSON over WS. Key message shapes:
- `{ action: "connect", endpoint: "opc.tcp://..." }`
- `{ action: "browse", nodeId: "..." }`
- `{ action: "read", nodeId: "..." }`
- `{ action: "methodcall", methodId: "...", args: [...] }`
- `{ action: "subscribe_events" }`

### Model Layer (`src/javascripts/ijt-support/models/`)
- `model-manager.mjs` — factory routing by `ResultMetaData.Classification`:
  - `1` → `TighteningDataType`, `3` → `BatchDataModel`, `4` → `JobDataModel`
- `ijt-base-model.mjs` — recursive property casting engine
- Linked-value contract: `{ type: 'linkedValue', value, link }` — **never change shape**

### Connection States (`connection-manager.mjs`)
Uses `CONNECTION_STATES` enum — not raw strings. Always import the enum when checking state.

### Event Queue (`event-manager.mjs`)
`maxSize=500` — oldest events dropped when full.

### View Level Constants (`views/tab-setup/endpoint-graphics.mjs`)
```js
const DEFAULT_VIEW_LEVEL = 3;  // Detailed (Basic=1, Simple=2, Detailed=3, Specialized=4, Settings=5)
```

---

## File Organisation Rules

### Root Level (standard entrypoints and configuration only)
Only standard files at root: `index.html`, `index.py`, `config.js`, `run_all_tests.py`,
`setup_project.py`, `run_docker_setup.py`,
`pyproject.toml`, `vitest.config.mjs`, `eslint.config.mjs`, `Dockerfile`, `docker-compose.yml`,
`docker-compose.smoke.yml`,
`Makefile`, `package.json`, `package-lock.json`, `playwright.config.mjs`,
`pyproject.toml`, `uv.lock`, `README.md`, `.env`, `.env.example`, `.gitignore`

### Root Directories
`.state/`, `docs/`, `logs/` (includes `logs/results/`), `scripts/`, `src/`, `tests/`

> **`.state/`** — pure runtime state (gitignored). Contains process JSON, locks, temp venvs. No code changes ever needed here.

### Root Placement Guardrails
- `scripts/create_structure.py` is the only scaffolding script location; do not add a root-level copy.
- `src/python/network_utils.py` is the only network helper location; do not add root-level import shims.
- `src/resources/css/nodeStyle.css` is the stylesheet location used by `index.html`.
- `src/resources/connectionpoints.json` and `src/resources/settings.json` are generated local runtime files; commit only the matching `*.default.json` templates.
- Do not add a root `conftest.py`; pytest fixtures live under `tests/`.
- Do not add root shell/bootstrap runners; use project-root `run_all_tests.py`.
- Do not add `scripts/run_tests.py` or `scripts/run_all_tests_bootstrap.py`; use project-root `run_all_tests.py`.
- Do not add a `Pytest/` directory; compatibility test material belongs under `tests/legacy/` when needed.

---

## Reference Files

| File | Covers |
|------|--------|
| `docs/SKILLS.md` ← **this file** | Full project map, rules, common mistakes, health check |
| `docs/DEVELOPMENT_GUIDE.md` | Development workflow, guardrails, prompt templates |
| `docs/skills/associated-entities-interpreter.md` | Interpreting `ResultMetaData.AssociatedEntities` |
| `docs/skills/endpointgraphics-tab-adder.md` | Adding new UI tabs (manager + view pattern) |
| `docs/skills/simulate-single-result-caller.md` | Wiring `SimulateSingleResult` method invocation |
| `docs/guides/ijt-support-guide.md` | JS core library map and contracts |
| `docs/guides/models-guide.md` | Model layer: parsing, casting, side effects |
| `docs/guides/result-model-guide.md` | Result model hierarchy and helpers |
| `docs/guides/views-guide.md` | UI layer: screens, tabs, styling |

---

## Health Check

Run these before and after code changes:

```bash
npx eslint src/javascripts config.js --config eslint.config.mjs --max-warnings 0
python -m pip check
python index.py
```

Expected results:
- ESLint exits with code 0, 0 warnings.
- `pip check` reports no broken requirements.
- Backend starts and logs WebSocket startup on port `8001`.
- Frontend responds on `http://localhost:3000`.

### Quick Full Test Run
```bash
python run_all_tests.py
```
Runs Python unit + integration tests, JS unit tests, ESLint, Bandit, mypy, pip-audit.
For CI check parity, run `python run_all_tests.py --phase1-python` for the
Python/static check and `python run_all_tests.py --phase1-js` for the
JavaScript/static check. The original `--phase1` flag still runs both checks
together for local convenience.
Every runner invocation writes `test-results/timing-latest.json` and
`test-results/timing-history.jsonl`, then appends the same payload to
`.state/timing-history.jsonl`. When delegated by the root runner, it also writes
the same schema-v1 payload (including `run_token`, 4-state `status`, and
per-stage `optional` and `exit_code` fields) atomically to
`IJT_CHILD_RESULT_FILE`. Use those files for Phase 1 drift analysis
instead of guessing from wall-clock totals.
Root Phase 2 invokes
separate Web Client suites for Python OPC UA, Python WebSocket backend, Python
WebSocket lifecycle, Playwright smoke, Playwright features, Playwright
regression, Docker in-image unit (`web-client-docker-unit`), and production
Docker smoke (`web-client-docker-smoke`). Each live/browser suite owns its own
OPC UA, WebSocket, and UI ports; Docker smoke gets root-runner host ports
3008/8011 plus a scoped Compose project, so failures are localized to one test
type and service lifecycle.
At the root-runner level, both Docker suites are prechecked like the server
Docker smoke: missing Docker or a stopped daemon is reported as a skipped suite.
Calling this Web runner directly with `--docker-only`, `--docker-unit-only`, or
`--docker-smoke-only` remains an explicit Docker validation request and fails if
Docker cannot run.
Vitest defaults (see `vitest.config.mjs`): **15s** per-test / hook timeout;
`maxWorkers` capped at half cores (max 8) standalone, or via
`IJT_VITEST_MAX_WORKERS` when the root runner nests Phase 1a JS suites.
The Playwright feature suite runs with `IJT_PLAYWRIGHT_FEATURE_WORKERS=4`
locally and defaults to one feature worker per GitHub shard in CI. Each worker
gets a dedicated WebSocket backend and OPC UA simulator by offsetting the base
`WS_TEST_URL` and `OPCUA_TEST_ENDPOINT` ports; the browser URL carries the
worker-specific WebSocket port through query parameters.
`IJT_PLAYWRIGHT_WORKERS` is the only environment variable consumed by
`playwright.config.mjs`; the runner sets it when it launches a Playwright
project.
Local browser install prerequisites live in `README.md`; corporate/offline
users need the documented `HTTPS_PROXY`, `PLAYWRIGHT_DOWNLOAD_HOST`, or
`PLAYWRIGHT_BROWSERS_PATH` path before running local Playwright installs.

Focused live-suite commands used by the root runner:

```bash
python run_all_tests.py --python-opcua-only
python run_all_tests.py --python-backend-only
python run_all_tests.py --python-lifecycle-only
python run_all_tests.py --playwright-smoke-only
python run_all_tests.py --playwright-features-only
python run_all_tests.py --playwright-regression-only
python run_all_tests.py --compatibility-smoke-only
python run_all_tests.py --docker-only
```

GitHub `ci.yml` runs this runner in two Phase 1 lanes: `web-client-python`
delegates to `--phase1-python`, and `web-client-js` delegates to
`--phase1-js`. The workflow invokes only those two runner entry points instead of
the individual pytest, Vitest, ESLint, mypy, Bandit, and audit commands, and the
split gives each language stack its own timing and failure surface. Combined
local `--phase1` runs the same Python and JavaScript lane boundary concurrently
after deterministic dependency preparation, then runs the timing-sensitive
Envelope performance budgets only after both lanes have exited. The repository
root runner uses `--skip-performance` for the parallel Web static suite and
invokes `--performance-only` as an isolated serial Phase 1b suite after every Phase 1a
worker has exited. runs the same root-runner Web Client live/e2e suites as local validation, split
by execution surface. `web-client-live-*` suites stay on `windows-latest` with
the Windows simulator package. Every `web-client-e2e-*` suite runs inside the
owned `ghcr.io/umati/ua-for-industrial-joining-technologies/ijt-browser-ci`
image, resolved from the reviewed
`.github/docker/ijt-browser-ci/image-pin.json` digest, then started with
`docker run --network=none`; Chromium, its Linux system dependencies, the
locked `@playwright/test` version, Python 3.14, and Node 24 are all baked into
the image. The host runner never executes
`npx playwright install chromium --with-deps`. No job-level `container:`
image is used —
container-job images are pulled by GitHub before any step runs, so a
`container:`-based browser lane would keep the browser image invisible to the
PR review diff and would not exercise the reviewed run-time contract.

The private Envelope performance suite is omitted from ordinary/public root
runs unless the private benchmark module is checked out. When the module exists
but its local ITBP fixture does not, the suite is shown explicitly as skipped.
runs the same root-runner Web Client live/e2e suites as local validation, split
by execution surface. `web-client-live-*` suites stay on `windows-latest` with
the Windows simulator package. Every `web-client-e2e-*` suite runs inside the
owned `ghcr.io/umati/ua-for-industrial-joining-technologies/ijt-browser-ci`
image, resolved from the reviewed
`.github/docker/ijt-browser-ci/image-pin.json` digest, then started with
`docker run --network=none`; Chromium, its Linux system dependencies, the
locked `@playwright/test` version, Python 3.14, and Node 24 are all baked into
the image. The host runner never executes
`npx playwright install chromium --with-deps`. No job-level `container:`
image is used —
container-job images are pulled by GitHub before any step runs, so a
registry outage would take the whole job down with no in-job retry,
fallback, or diagnostics. Browser Features keeps two Playwright shards
and each suite receives an isolated `IJT_WEB_TEST_RESULTS_DIR`, so
JUnit, coverage, Playwright, and timing artifacts cannot overwrite another
suite's files.
Web Client — Browser Compatibility Smoke is deliberately outside the bulk
browser logic lane. `python run_all_tests.py --compatibility-smoke-only` uses
default ports OPC UA 40468, WebSocket 8004, and HTTP 3007 unless explicit
endpoint/env overrides are provided. It runs
`playwright.compatibility-smoke.config.mjs`,
launches the configured real browser channel, and executes only the two
audit-derived specs under `tests/e2e-compatibility-smoke/`: Result bundle import
through the visible file chooser and Result bundle JSON export through browser
download handling. The GitHub workflow
`.github/workflows/web-client-compatibility-smoke.yml` is schedule/manual only
and opens or closes the stable issue key
`[Web Client Compatibility Smoke] windows-latest / msedge` from real red/green
results.

If the checked-in simulator binary directory is absent, Web `setup_project.py`
and `run_all_tests.py` call shared `scripts/simulator_extract.py` so every
**present** Release 2 simulator ZIP is extracted (locked staging → rename-aside) into its own folder
(`OPC_UA_IJT_Server_Simulator` / `OPC_UA_IJT_Server_Simulator_Linux`). Launch still
prefers the platform binary. Full IJT clone required for auto-extract; otherwise
set `OPCUA_SIMULATOR_EXE` / `OPCUA_SERVER_URL`.

### Browser Runtime WebSocket Config

`config.js` must not hardcode service port `8001`. The hosting page supplies
the production default through `window.__IJT_RUNTIME__`, and tests can override
`wsHost`, `wsPort`, or `wsProtocol` through the page URL. This is required for
the Playwright feature worker pool; do not replace it with static service ports.

Browser E2E fixtures that use the backend must wait for the explicit
`window.__IJT_APP_READY__` marker before interacting with endpoint tabs. The
marker is set only after the WebSocket connects, Settings are loaded, and the
initial view level has been applied. Smoke tests that intentionally run without
a backend should keep using the basic DOM shell wait, not the backend-ready
marker.
The shared backend-backed `app` fixture must seed a test-local `LOCAL`
connection point with `autoconnect=true` before page load so endpoint tabs exist
without depending on a developer's runtime profile. Servers E2E is the exception:
it owns a separate isolated `LOCAL` profile with `autoconnect=false` because it
tests the Servers management page itself.

CI Browser Features uses GitHub matrix sharding plus one Playwright worker per
shard by default. Do not reintroduce two active parallelism layers in CI.
Local/manual feature runs can still use the four-worker owned backend/server
pool. The feature suite's child timeout is configured by
`IJT_PLAYWRIGHT_FEATURE_TIMEOUT` and the root runner uses the larger
`IJT_WEB_E2E_FEATURES_TIMEOUT` so Playwright artifacts are written before the
root process kills the suite. Retry only timeout-killed feature runs; do not
retry assertion failures into green.

### Web Test Backend Manager

`tests/test_infra/backend_manager.py` is the foundation for managed live-suite
service ownership. It fails on already-open managed ports instead of silently
adopting shared services, emits backend lifecycle events, and probes health
through the full WebSocket -> OPC UA contract: handshake, `connect to`,
`namespaces` envelope validation, and `terminate connection`. The current root
split already applies owned ports at the runner level; future work can migrate
per-test lifecycle internals to this manager without returning to a monolithic
suite.

### Playwright Endpoint Readiness

Endpoint tab buttons expose durable readiness attributes:
`data-opcua-connection-state`, `data-opcua-subscription-state`, and
`data-opcua-tightening-system-state`. Playwright helpers must wait on those
attributes becoming `connected`.
Browser WebSocket disconnects mark existing endpoint tabs disconnected; when
the WebSocket reconnects, active endpoint managers reissue their OPC UA connect
request and drive the same attributes back to `connected` after the backend
confirms connection, subscription, and IJT Tightening System discovery.
Disconnect handling must not request namespaces again. `src/javascripts/ijt-support/node-id.mjs`
is the shared formatter for browser NodeId strings, cache keys, method paths,
and WebSocket reads. Numeric zero remains `i=0`, while explicit String, GUID,
and ByteString types use `s=`, `g=`, and `b=` separators.
End users should see the compact endpoint readiness pill near the endpoint URL:
`Ready` means connected, subscribed, and IJT Tightening System discovered.
Keep the detailed checks in the expandable diagnostics panel with a distinct
`Readiness diagnostics` header and separate diagnostic rows; do not restore a
full endpoint `Connection` tab for the three readiness labels.
Do not use visual CSS classes such as `.onColor` as connection readiness
signals; those classes are presentation details for the status display.
Joint Demo Playwright actions must also wait until the active
`ProductInstanceUri` label is resolved from server discovery, a selected server
tool, or an explicit non-sample Settings value before clicking `SelectJoint` or
`StartSelectedJoining`; bundled sample fallback labels do not satisfy this
readiness contract.

### Playwright Selector Contracts

Use semantic selectors for controls that can move inside reusable header
widgets. The Consolidated Result dropdowns expose
`data-ijt-result-control="type"`, `"result"`, and `"view"`; Playwright tests
must use those hooks instead of positional selectors such as
`.resultheader select:first-of-type`.

Use the rendered tab label exactly. The address-space tab is `Address Space`
with a space, not `AddressSpace`.
Address-space expansion tests must use stable node identity metadata:
`data-opcua-node-id`, `data-opcua-browse-name`, and normalized
`data-opcua-node-class`. The first visible tree button may already be open or
may be a leaf, so treating the first button click as "expand" is incorrect.
Use explicit browse-name/node-id helpers such as `expandByBrowseName(['Server'])`
and assert named children such as `ServerStatus`.

Direct backend WebSocket E2E tests validate the backend response envelope. The
`namespaces` command returns `data.namespaces`; the `browse` command returns
`data.nodes`. Do not assert that `resp.data` itself is the array.
Namespace assertions must use real namespace URIs such as
`http://opcfoundation.org/UA/`, `http://opcfoundation.org/UA/IJT/Base/`, and
`http://opcfoundation.org/UA/IJT/Tightening/`; do not assert the non-URI token
`OpcUa`.

Simulator method buttons must render valid default values for required numeric
arguments. `SimulateEvents` and `SimulateConditions` default to event type `1`,
and `SimulateBulkEvents` defaults to event type `1` and count `3`.
The Methods page groups server calls by address-space domain: `Simulations`,
Asset Management, Joining Process Management, Joint Management, and Result
Management. Simulations is a parent domain with `Simulate Results` and
`Simulate Events and Conditions` child sections. Direct result methods such as
`SendSimulatedBulkResults` belong to Simulate Results. Method guidance and
argument defaults come from backend-shipped metadata that augments committed
settings defaults, so new methods can gain grouping and UX hints without
hardcoding all presentation rules in the browser.
Keep method inputs visible; improve usability with prefilled defaults instead
of hiding arguments. `ProductInstanceUri`-based methods use the live
`Tool.ProductInstanceUri`, including `GetJoiningProcessList` and `GetJointList`.
Live tool, joint, joining-process, and URI discovery belongs to the endpoint's
`MethodGraphics` instance, never shared Settings; otherwise concurrent server
tabs overwrite each other's defaults. Concurrent activation signals share one
discovery operation. Operators can choose Recommended
defaults or Last used values per method; saved values are browser-local,
method-scoped, and deliberately restore only scalar inputs and LocalizedText so
stale structured entity references are never silently replayed. Results output
in the Methods page must show formatted JSON payloads so operators can inspect
returned values, not just pass/fail status. `EntityDataType[]` editors retain
their selected identifiers until explicitly removed or the method card is
reset.
Endpoint headers must present the endpoint as a labeled, high-contrast identity
block beside readiness. Use `data-opcua-endpoint-url` for automation, preserve
the complete URL in the native title, and do not rely on visual truncation as
the only representation of an endpoint.

---

## Common Mistakes to Avoid

1. **Never** create `network_utils.py` at project root — it lives in `src/python/`. `setup_project.py` and `run_docker_setup.py` are **canonical at project root** (the Makefile invokes them there; never add duplicates to `scripts/`).
2. **Never** use `from network_utils import ...` in test files — use `from python.network_utils import ...`.
3. **Never** use `venv\Scripts\python.exe` in docs/scripts — use `python` (venv activated by `run_all_tests.py`).
4. **Never** subscribe events on individual method nodes — always use the Server node.
5. **Never** use raw string connection states in JS — use `CONNECTION_STATES` enum.
6. **Never** change linked-value object shape `{ type, value, link }`.
7. Treat `scripts/create_structure.py` as scaffolding only; do not run it as part of normal development.
8. **Never** use visual CSS classes such as `.onColor` as Playwright endpoint readiness; use endpoint tab `data-opcua-*` state attributes.
9. **Never** use positional result-header selectors in Playwright; use `data-ijt-result-control`.
10. **Never** assert raw arrays for backend WS `namespaces` / `browse`; assert `data.namespaces` / `data.nodes`.
11. **Never** send empty numeric simulator method arguments from the Web UI; define a valid default or require user input before calling.
12. **Never** include local virtualenvs or generated test artifacts in Docker build context; keep `.venv/`, `.venv_test/`, `.venv_ci/`, `node_modules/`, `test-results/`, and `tmp/` ignored by the ROOT `.dockerignore` (there is no Web Client `.dockerignore`).
13. **Never** reintroduce a broad root Web Client live suite; add or adjust the narrow live/browser suite that owns the affected test type and service lifecycle.
14. **Never** add a hard-coded `404` or `requestfailed` assertion for a URL that belongs to an optional private module (e.g. the company-specific `envelope/` submodule). Add the path prefix to `OPTIONAL_PRIVATE_MODULE_PATHS` in `tests/e2e/smoke.spec.mjs` instead.
15. **Never** use `waitForTimeout` + a one-shot assertion to wait for OPC UA async result propagation in E2E tests — use `expect.poll()` with an explicit timeout so the test retries until the value stabilises.

## Optional Private Envelope Module

Envelope is an optional private Git submodule mounted at `src/javascripts/views/envelope`. The public Web Client must continue to work when that submodule is unavailable.

Use the local setup commands only when you have access to the private Envelope repository:

```powershell
python .\setup_project.py
python .\setup_project.py --private-modules-pinned
python .\setup_project.py --skip-private-modules
```

When the submodule is present and `run_all_tests.py` runs with `--private-modules auto` or `require`, its private-module lane validates the Envelope module with `npm run lint:all`, `npm test`, and the Envelope Python unit tests (`src/javascripts/views/envelope/python/tests`).

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `IJT_SYNC_PRIVATE_MODULES` | `1` locally, skipped in Docker/GitHub Actions | Best-effort sync for optional private submodules such as Envelope. Set to `0` to skip. |
| `OPCUA_TEST_ENDPOINT` | `opc.tcp://localhost:40451` | OPC UA server endpoint for direct live tests; runner auto-launch uses `opc.tcp://localhost:40463` |
| `OPCUA_SERVER_URL` | `opc.tcp://localhost:40451` | Runtime OPC UA server override; when set, auto-launch is skipped |
| `WS_PORT` | `8001` | WebSocket backend port |
| `WS_TEST_URL` | `ws://localhost:8001` | Test WebSocket URL; root split suites override this per suite |
| `UI_TEST_PORT` | `3000` | Playwright static UI server port; root split suites override this per browser suite |
| `UI_TEST_BASE_URL` | `http://127.0.0.1:3000` | Playwright base URL; root split suites override this per browser suite |
| `IJT_PLAYWRIGHT_WORKERS` | `2` in CI, `1` in direct local Playwright config | Playwright worker count consumed by `playwright.config.mjs`; the runner sets it for project-specific runs |
| `IS_DOCKER` | (unset) | Set to `true` inside Docker containers; uses container-provided Python |
| `IJT_OPCUA_HOST_REWRITE` | (unset) | Set to `true` only when a Docker container must rewrite `localhost` / `127.0.0.1` OPC UA endpoints to `host.docker.internal` |
| `IJT_SKIP_OPCUA_STARTUP_CHECK` | (unset) | Smoke-stack-only switch that skips the external OPC UA readiness probe while validating the immutable Web Client image; normal setup and runtime must leave this unset |
| `GITHUB_ACTIONS` | (unset) | Set by GitHub Actions; uses runner-provided Python |
| `CI` | (unset) | Enables CI behavior; local `--ci-mode` still uses `.venv_ci` |
| `OPCUA_SIMULATOR_EXE` | (unset) | Path to simulator binary for auto-launch |
| `IJT_SIMULATOR_INSTANCE_ROOT` | `{RUNNER_TEMP or temp}/ijt-sim` | Optional short root for runner-owned simulator copies; each port gets its own child directory |
| `IJT_DOCKER_BUILD_TIMEOUT` | `1200` | Docker image build timeout in seconds |
| `IJT_DOCKER_TIMEOUT` | `90` | Docker HTTP readiness timeout in seconds |
| `OPCUA_WATCHDOG_INTERVAL_SEC` | `3600` | Optional asyncua watchdog interval override; invalid values fall back to the default |

The main and subscription OPC UA clients both request a 600,000 ms session timeout, matching the simulator's supported maximum. The repository-wide readiness probe uses the same value. Per-request and connection-handshake timeouts remain separate and shorter.

### Server Auto-Launch & Port Isolation

Local multi-worker browser feature runs monitor every runner-owned native
simulator process. If one worker simulator exits while Playwright is active,
the owner restarts that port-specific instance so the backend's bounded
connection retries can recover. The runner records the exit and restart in its
notes; browser fixtures never own native process lifecycle.

This client's split live suites auto-launch dedicated server instances on
assigned root-runner ports (starting at **40463**) through the copy-and-patch
mechanism: copy the binary, patch `server_configuration.json`, and manage the
process lifecycle. Port 40451 is never used by this test runner.
Every managed WebSocket backend, including single-worker runs, receives its own
result-scoped `IJT_RUNTIME_RESOURCES_DIR`. Multi-worker feature runs seed one
profile directory per WebSocket port before backend startup; fixtures reassert
the expected worker `LOCAL` endpoint at test start and restore the prior profile
at teardown. Worker restart or teardown failure therefore cannot expose another
worker's empty or Servers-edited profile.
When the runner sets `OPCUA_TEST_ENDPOINT`, browser fixtures explicitly seed their isolated `LOCAL`
connection point and restore the exact saved runtime profile afterward. The WebSocket backend must never
rewrite or persist a server profile from `OPCUA_TEST_ENDPOINT`; that variable is test-process configuration.
`OPCUA_SERVER_URL` is the explicit direct-launch server override. Direct setup removes test-only endpoint and
resource-directory variables from the backend environment and restores `LOCAL` from the committed template
while preserving additional personal profiles.
The committed `connectionpoints.default.json` keeps only the shared `LOCAL` endpoint. The backend creates
the ignored runtime `connectionpoints.json` from that template, so developers can add local controller endpoints
without breaking repository hygiene checks.
`connectionpoints.json` uses a normalized schema with `schema_version` and a `connectionpoints` list. Server-profile
saves must acknowledge success or failure over WebSocket, validate each endpoint row, and write atomically through
a unique per-write temporary file before replacing the runtime file. Keep one `.bak` backup when replacing an existing file.
The Servers **Test** action is a single, non-invasive connection probe. It must disable its row while active and
reject duplicate clicks, while normal user connections retain their resilient retry policy.
If the runtime JSON is corrupt or partially written, the backend should load the `.bak` backup before returning an
exception. Duplicate endpoint addresses are not valid server profiles; preserve the first valid row and reject/filter
later duplicates case-insensitively.
The Servers UI must treat endpoint reachability as per-row state: unreachable endpoints may show `Failed`, but they
must not block saving other valid rows or adding a new valid OPC UA endpoint. Invalid rows should show inline status
messages in the row status column, and save requests must clear their in-flight state if the backend does not
acknowledge within the bounded timeout. Keep the user workflow simple: add or edit rows, optionally use `Test` to
check reachability without opening a tab, click `Save`, and use `Export`, `Import`, or `Reset to defaults` for profile
handoff and recovery. The `Test` action must use the backend's non-invasive `test connection` command; it must not
send normal `connect to` / `terminate connection` messages that would replace or close an established endpoint tab.
Tests should cover backend schema normalization/validation, backup recovery, default reset, duplicate
rejection/filtering, frontend invalid-row status behavior, save acknowledgement timeout cleanup, and the
export/import/reset/test controls.

Runner-owned OPC UA simulator launches write `opcua-server-<port>.out.log` and
`opcua-server-<port>.err.log` under `test-results/` (or `IJT_WEB_TEST_RESULTS_DIR`
when set). Watchdog restarts write separate `opcua-server-<port>-restart-<n>.out.log`
and `.err.log` files, record each dead process once, and force the suite result
to fail even if remaining tests pass or time out. The pool runner performs a
final exit check after stopping the watchdog, and the single-worker owned
service path checks its runner-owned native simulator process (not Docker
containers or external endpoints) before teardown. The runner also exports `IJT_OPCUA_PRESTARTED_PORT=<port>` after an
owned simulator reaches OPC UA protocol readiness. Live/integration pytest fixtures use that
marker to fail fast with the captured log paths if the runner-owned port closes
before fixture startup; they do not spawn a fallback EXE on a different,
unpatched port. Fixtures also run OPC UA protocol probes and a backend-only
WebSocket JSON dispatch probe after TCP ports open so first tests do not consume
the simulator/backend warmup window. The WebSocket readiness probe must remain
non-mutating; direct OPC UA readiness owns the simulator protocol check.
Runner-side simulator failure extraction lives in `tests/python/_live_server_readiness.py`.
The bounded startup retry is capped by `MAX_SIMULATOR_LAUNCH_ATTEMPTS` and only
matches `SIMULATOR_RETRY_TRIGGERS`; never generalize it to retry unknown
readiness failures.

On Windows, runner-owned simulator copies live under a short temp root
(`RUNNER_TEMP\ijt-sim\<port>` on GitHub Actions, the system temp fallback, or
`<SystemDrive>\ijt-sim\<port>` if the temp root is still too long) instead of
`tmp\server_instance_<port>` inside the repository. The simulator generates
long PKI certificate filenames and rejects install paths that exceed its own
safe path-length threshold. Logs stay under `test-results/` so CI artifacts
still capture startup failures; only the short-lived simulator copy moves to
temp.

For the full port assignment table, auto-launch mechanics, and venv rationale, see
[`docs/TEST_TIERS.md`](../../../../docs/TEST_TIERS.md).

## Coverage maintenance policy

The existing 95% coverage thresholds remain regression buffers. Obtain current
coverage from the CI artifact or local runner rather than maintaining volatile
percentages here. Improve it through behavior-valid tests only; do not exclude
production paths to increase the reported result.
