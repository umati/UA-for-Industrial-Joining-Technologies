# IJT Test Client — Developer Reference

User setup and commands are in the [README](../README.md). Pip deployment and
source reuse are in the [shared integration guide](../../../../docs/PYTHON_CLIENT_INTEGRATION.md).
This document describes contributor architecture and test rules.

Full technical reference: [`opc-ua-server-context.md`](../../../../OPC_UA_Servers/Release2/docs/opc-ua-server-context.md)

---

## Running Tests

```bash
# Full suite — OPC UA server auto-launched if needed
python run_all_tests.py

# Skip the default Excel report only when explicitly needed
python run_all_tests.py --excel=never
```

Use `run_all_tests.py` as the canonical qualification entry point. Pass `--profile FILE`
to validate against a real Target Server instead of the simulator (see
[`docs/TARGET_SERVER_CU_GUIDE.md`](TARGET_SERVER_CU_GUIDE.md)).
Direct pytest is supported for focused developer diagnostics, but does not
bypass manifest integrity, method permissions or physical-workflow approvals.

See [`docs/test-results.md`](test-results.md) for report formats, skip/xfail explanations, and Excel output details.

`python run_all_tests.py` is the full orchestrator. Phase 1 runs static,
security, unit, type, and formatting checks. Phase 2 runs the live
server-facing specification test suite and defaults to `specification_tests` so
unit tests are not duplicated after Phase 1. Phase 2 appends helper coverage
diagnostics to `test-results/coverage-combined.xml` and disables only the live
coverage fail-under gate; the hard helper coverage gate belongs to the Phase 1
unit stage and is currently 95%.

### Report Output Behavior

- `run_all_tests.py` writes JUnit XML to `test-results/pytest-live.xml` by default (or `--junit-xml FILE`).
- Live CU coverage output is `test-results/cu-coverage-report.json`; unit-stage plugin output is redirected to `test-results/cu-coverage-report-unit.json` when CU-marked tests are collected.
- In each `by_cu` row, `outcome` is the raw execution rollup kept for compatibility; `compliance` is the conservative report status consumed by GitHub/Excel. New tooling should read `compliance`.
- The live CU coverage report includes workbook traceability for the checked-in Test Cases workbook: 369 expected TC header rows grouped by official CU, positive/negative classification, CTT-automation/review/spec-link metadata, and optional exact row links from `@pytest.mark.workbook_ref("Sheet", [row])`.
- Unit-only and collect-only pytest sessions must not write or overwrite the live CU coverage report.
- Excel generation mode is controlled by `--excel {never,on-success,always}`.
- Default is `always` locally and in CI; the simulator Excel post-step is non-fatal. When tests fail, the workbook is diagnostic and includes a red warning banner.
- Excel output path defaults to `test-results/report.xlsx` and can be overridden with `--excel-out FILE`. A `--profile`/`--endpoint` target run always writes its own `<output-dir>/report-controller.xlsx` and copies it to `--excel-out FILE` only when that flag is explicitly passed.
- For target runs the workbook step is *not* non-fatal: only the declared policy skips (`--excel=never`, `--excel=on-success` after failures) are benign. A completed spec run whose JUnit XML or run-scoped CU coverage JSON is missing fails the target run instead of reporting a benign skip.
- Excel and GitHub Actions summaries include explicit Validation Health and Server Support Coverage metrics, capability support, Action Items, Scope Notes, Facet Breakdown, CU Detail, and diagnostics when the live CU coverage report is present. `test-results/report-baseline.json` is an internal trend snapshot; reports do not render baseline-driven deltas or a public composite grade.
- Report wording separates `Server capability profile`, `Reference IJT facet`, `Reference full CU set`, `Server Supported CUs`, `Server Support %`, `Supported CUs Validated %`, `Result`, `Status`, and `Primary Reason` for public clarity.
- `report-baseline.json` is local/job-local in the current implementation; do not add GitHub Actions cache or cross-run baseline download without a separate security review.
- Missing phase1 tools are auto-installed locally by default; CI keeps auto-install off by default for reproducibility.
- Use `--no-auto-install-tools` to disable local auto-install, or `--auto-install-tools` to force-enable it.

For opt-in isolated runs, follow the
[parallel-run guide](TARGET_SERVER_CU_GUIDE.md#isolated-parallel-runs).
Environment preparation is automatic and serialized only during startup.
An active run holds a shared environment lease, so a dependency update must fail
promptly rather than mutate that environment. Keep the actual pytest process
leased after launcher exit, preserve failed-run temp, and do not reintroduce
checkout-wide cleanup in isolated mode. Normal environment-writing runs
invalidate the reuse receipt before starting.
Live-target launch tests must cover the real `python -u -m pytest` command,
preserving unbuffered output while routing through the shared lease helper.
Before importing tests, child processes also verify controller-campaign and
environment generations so a delayed child cannot join a replacement campaign
or use an environment changed after its launcher exited.
Default isolated lanes retain finished reports for 24 hours, always keeping the
newest unlocked finished run. Recognize owned terminal markers, measure the
newest artifact mtime, and keep the external `.run-locks/<run-id>.lock` lease
held during deletion for Windows safety. Never prune custom output directories,
active/crashed/unknown runs or linked artifacts. Honor the original no-delete
setting before isolated mode enables its internal cleanup bypass.

### Environment Variables

| Variable | Default | Description |
|---|---|---|
| `OPCUA_SERVER_URL` | raw pytest: `opc.tcp://localhost:40451`; runner auto-launch: `opc.tcp://localhost:40462` | OPC UA server endpoint URL |
| `OPCUA_SIMULATOR_EXE` | (none) | Path to simulator binary for auto-launch |
| `OPCUA_CAPABILITIES_FILE` | (none: all CUs claimed) | SUT manifest (`*.sut.yaml`) providing the authoritative CU claims; the auto-launched checked-in simulator uses `target_server_cu_profiles/simulator.sut.yaml` when this is unset. A manifest that **is** selected but is missing, unreadable, or invalid fails pytest configuration — it never silently disables CU gating |
| `OPCUA_STARTUP_TIMEOUT_SEC` | `30` | Seconds to wait for server OPC UA readiness |
| `OPCUA_TARGET_SERVER_PROFILE` | (none) | SUT manifest driving a Target Server run; also supplies the session security/authentication applied to every client |
| `OPCUA_REQUEST_RESULTS_FILTER_STRATEGY` | (none, uses profile or `sequence_number`) | Override the `RequestResults` filter strategy: `sequence_number`, `timestamp`, or `both` |
| `OPCUA_TARGET_INTERACTIVE_PROMPTS` | (none) | Set by the runner for `--interactive-prompts`; only then may `authentication.source: prompt` ask the operator for credentials |
| `SKIP_VENV_INSTALL` | (none) | Set to `1` to skip locked dependency synchronization; use only with an already prepared environment |

### Zero-Escape Testing Tools (Phase 1, auto-detected)

`ruff` (lint+format), `mypy` (types), `bandit` (security), `pip-audit` (CVE scan),
`semgrep` (static analysis), `pyright` (strict type checking — **advisory, non-blocking**), `detect-secrets` (secrets).
pip-audit uses the PyPI JSON endpoint preflight, local project cache, spinner disabled, and short timeouts; network/TLS/timeout outcomes are SKIP, not PASS/FAIL. Fixable CVEs fail the suite; advisory-only CVEs may pass with an explicit note.
The runner prepares uv automatically, then synchronizes runtime and development dependencies
from this client's `uv.lock` using `uv sync --locked --group dev`. Normal local
runs use `.venv_test`; local CI-mode runs use `.venv_ci`. Edit dependencies in
`pyproject.toml` and run `uv lock` to update them; never hand-edit the lock.
The runner invokes Pyright with the active Python interpreter (`.venv_test` normally, `.venv_ci` for local `--ci-mode`) so installed dependencies are resolved consistently during local checks.
`mypy` is blocking in local Phase 1 and uses the same command as CI:
`python -m mypy . --ignore-missing-imports --no-error-summary`. Its output is
written to `test-results/mypy.txt`, so strict type issues in specification_tests files
are caught before CI.

A **Python pytest suite** that validates an OPC UA server implementing the
[OPC UA Industrial Joining Technologies (IJT)](https://reference.opcfoundation.org/IJT/Base/v100/)
companion specifications against a live OPC UA IJT server.

Test areas: address space structure, asset management, result retrieval, event
subscriptions, joining process management, joint management, and conformance units
from the IJT specification.

Optional Machinery companion-model checks live in
`specification_tests/test_optional_machinery_item_state.py`. They have no
`requires_cu` or conformance marker and do not add an IJT CU. Missing Tool
MachineryItemState is skipped; exposed nodes are checked for namespaces,
references, types and scalar data types. Good values must be LocalizedText and
a standard Machinery state NodeId. Non-Good values are not required to be Good.
Checks are read-only, allow derived types and localized labels, and do not
require simulator-specific states or an atomic cross-node snapshot.
`CurrentState.Name` and `Number` are also checked when present, but are not
required. Name uses the Machinery state QualifiedName; Number uses standard
StateNumber values 0 (NotAvailable), 1 (OutOfService), 2 (NotExecuting) or
3 (Executing), not a state NodeId. Their values are checked independently so
normal transitions between reads do not produce false mismatch failures.
`MachineryItemState.AvailableStates` is checked when exposed: a one-dimensional
NodeId array referencing a nonempty, duplicate-free subset of standard Machinery
states. Other servers may restrict states per instance, so the four-state
simulator set is not required. Non-Good values are not treated as valid samples.

OPC UA core checks marked `opcua_core` live in
`specification_tests/test_server_core_model.py`,
`specification_tests/test_server_certificate.py` and
`specification_tests/test_event_notifier_hierarchy.py`. They have no
`requires_cu` marker and do not add an IJT CU. They check ServerArray and
NamespaceArray identity, nonempty and unique ServerArray entries, and whether
remote entries overlap NamespaceArray URIs with the OPC Foundation prefix.
The prefix check is a heuristic, not by itself proof that a URI cannot identify
a Server. OPC 10000-5 Sec 6.3.1 does not expressly state the test's blanket
uniqueness rule. Investigate the actual URI and applicable requirement before
classifying a failure. The checks also inspect NamespaceMetadata Objects (OPC 10000-5
Sec 6.3.1, 6.3.13 and 6.3.14), the Server Certificate subjectAltName URI and
authorityKeyIdentifier (OPC 10000-6 Sec 6.2.2), and the HasNotifier hierarchy
with EventId delivery at the JoiningSystem, ResultManagement and Server
notifiers (OPC 10000-3 Sec 7.17 and 7.18, OPC 10000-5 Sec 6.4.2). Optional parts that a Server does
not expose are skipped. Two checks in `test_server_core_model.py` (`test_server_array_entries_are_non_empty_and_unique`
and `test_namespace_metadata_mandatory_properties_are_readable`) currently carry `xfail(strict=False)` for known
simulator server issues (repeated local URI in `Server.ServerArray` and `BadUnexpectedError` when reading
`StaticNodeIdTypes`), so compliant servers report `XPASS` while simulator CI remains green.

---

## Critical Technical Requirements

| Rule | Detail |
|------|--------|
| **No `get_children()`** | Hangs on complex server nodes — use `_browse_refs()` from `helpers/node_discovery.py` |
| **Always `asyncio.wait_for`** | Every OPC UA call and browse must have a timeout (15–20 s) |
| **Namespace indices are runtime** | Never hardcode `ns=7` etc. — always resolve via `ns_indices[NS_IJT_BASE]` |
| **Multi-exception syntax** | Always write `except (A, B):` in this project; `except A, B:` is not allowed |
| **Simulate path** | SimulateSingleResult etc. live under `Simulations/SimulateResults/` — NOT under ResultManagement |
| **GetLatestResult needs Timeout** | Signature is `GetLatestResult(Timeout: Int32)` — pass `ua.Variant(5000, ua.VariantType.Int32)` |
| **include_traces = True** | All SimulateSingleResult calls should pass `True` for include_traces |
| **Choose result packaging explicitly** | `send_as_refs=True` requests reference stubs; `False` requests inline children. Combined-result tests check both modes; do not force reference mode in every call. |
| **ResultState values** | Machinery Result NodeSet uses `1=Completed`, `2=Processing`, `3=Aborted`, `4=Failed`; do not use stale `1=Processing`, `2=Completed` mappings |
| **Presentation is not identity** | Do not infer result classification or counter scope from human-readable metadata descriptions. Use standard classifications, owned result relationships and the reviewed counter selector; an explicitly configured `counter_name` remains an exact match. |
| **node.session not node.server** | asyncua 1.2+ renamed the attribute — use `node.session` |
| **Annotate empty accumulators** | `check_untyped_defs = true`; dynamic OPC UA lists such as `all_values = []` need explicit types, usually `list[Any]` |
| **Bandit `nosec` IDs only** | Keep `# nosec Bxxx` comments to valid Bandit IDs only; put explanations on a separate comment line to avoid `Test in comment` warnings |

---

## Result, Trace and Stateful Regression Contracts

These checks distinguish vendor-neutral specification assertions from the
simulator's generated-data contract; passing simulator regressions is not a
claim that a physical Controller has been validated.

| Test module | Contract |
|---|---|
| `specification_tests/test_consolidated_results.py` | Capability-gated checks inspect decoded child metadata and classification-dependent content in inline and reference modes. Simulator-only cases additionally require exact Batch/Sync child counts, unique IDs, final state/counters and inline parent links; Batch reference progression checks stable parent/child IDs, growing snapshots and full-child event closure. |
| `specification_tests/test_identifiers.py` | Simulator-only reset-mode and exact filtering regressions test isolated generated state, structured identifier fields and cleanup. Name/ID/token aliases and the last-stored external latest policy are simulator behavior, not universal vendor requirements. |
| `specification_tests/test_asset_operations.py` | The existing opt-in disable/enable test reads the original Boolean Enabled state, observes both transitions and restores the original value in `finally`. Without an observable Enabled node it skips before mutation, rather than assuming the Tool originally enabled. |
| `specification_tests/test_result_trace_data.py` | Required fields are checked on every step trace. Point counts must be UInt32 values, not coerced strings or Booleans; Values must be arrays with lengths matching NumberOfTracePoints. |

Choose `send_as_refs` to match the assertion: inline children carry full payloads,
while reference stubs carry metadata and empty content. Exact simulator-generated
counts, counter values and partial-event sequences belong only in simulator-gated tests.
Configured controller counter-delta obligations still require their own before/after
proof; a successful method call or InterventionResult does not replace it.
Keep generic optional-capability checks separate, retain mutation opt-ins and
target-server authorization, and treat cleanup failures as test failures.

Shared result collection subscribes to Machinery `ResultReadyEventType`, including
its IJT subtypes, so mixed-domain Job children such as quality and vision results
are not excluded. These children use Machinery metadata without an IJT
`Classification`. They can close their referenced result evidence when completed,
but cannot confirm a joining operation or satisfy an IJT classification check.

Positive simulator counter/reset/size checks use an exposed Batch, not the first
entry from GetJoiningProcessList (which may be a Program). Their function-scoped
fixture sets counter 3/size 10 to allow both directions and three increments,
then returns the isolated simulator to counter 0/size 5. This is explicit test
baseline cleanup, not preservation of arbitrary preexisting state. The fixture
does not initialize or reset a target server; target manifest policy is retained.

## Server & Environment

```
Endpoint:       opc.tcp://localhost:40451   (override: OPCUA_SERVER_URL env var)
Binary:         OPC_UA_Servers/Release2/OPC_UA_IJT_Server_Simulator/opcua_ijt_demo_application.exe
                (Linux: .../OPC_UA_IJT_Server_Simulator_Linux/opcua_ijt_demo_application)
Extract:        shared scripts/simulator_extract.py — every present ZIP under Release2
                is extracted (locked staging → rename-aside) into its own folder before auto-launch
Python:         3.14+  (normal test venv at .venv_test/; local --ci-mode venv at .venv_ci/)
Key packages:   asyncua (locked to 2.2.0 in uv.lock, keeping Web/Test/Console/Performance aligned on the same released version), PyYAML>=6.0, pytest>=9.0.3, pytest-asyncio>=1.3.0, pytest-timeout>=2.4.0
Run tests:      .venv_test/bin/python -m pytest -v          (Linux, normal mode)
                .venv_test\Scripts\python -m pytest -v      (Windows, normal mode)
Auto-launch:    well-known paths after extract; or set OPCUA_SIMULATOR_EXE=<path>
```

Namespace indices resolve dynamically — always use the URI constants in `helpers/namespaces.py`:
```
NS_OPC_UA           http://opcfoundation.org/UA/
NS_DI               http://opcfoundation.org/UA/DI/
NS_AMB              http://opcfoundation.org/UA/AMB/
NS_IA               http://opcfoundation.org/UA/IA/
NS_MACHINERY        http://opcfoundation.org/UA/Machinery/
NS_MACH_RESULT      http://opcfoundation.org/UA/Machinery/Result/
NS_IJT_BASE         http://opcfoundation.org/UA/IJT/Base/
NS_IJT_TIGHTENING   http://opcfoundation.org/UA/IJT/Tightening/
NS_APP              urn of the server application namespace (simulator-specific)
```

---

## Address Space Navigation Map

```
Objects/
└── TighteningSystem  (JoiningSystemType, IJT Base ns i=1005)
    ├── Identification          (DI ns)
    ├── AssetManagement         (IJT Base ns)
    │   └── Assets/
    │       ├── Controllers/, Tools/, Batteries/, Servos/, Sensors/
    │       ├── PowerSupplies/, Cables/, Feeders/, MemoryDevices/
    │       ├── Accessories/, SubComponents/, SoftwareComponents/, VirtualStations/
    ├── ResultManagement        (Machinery/Result ns)
    │   ├── Results/
    │   ├── GetLatestResult(Timeout: Int32)        ← Timeout is REQUIRED
    │   ├── GetResultById(ResultId: TrimmedString, Timeout: Int32)
    │   ├── GetResultIdListFiltered(...)            ← optional/profile-dependent; presence checked by Executable
    │   ├── ReleaseResultHandle(...)                ← optional/profile-dependent
    │   ├── AcknowledgeResults(...)                 ← optional/profile-dependent
    │   ├── RequestUnacknowledgedResults(...)       ← optional/profile-dependent
    │   └── RequestResults(...)
    ├── JoiningProcessManagement (IJT Base ns)
    ├── JointManagement          (IJT Base ns)
    └── Simulations              (App ns)           ← ALL simulate methods here
        ├── SimulateResults/
        │   ├── SimulateSingleResult(type:UInt32, includeTraces:Boolean)
        │   ├── SimulateBatch_Or_Sync_Result(class:Byte, numChildren:UInt32,
        │   │                                includeTraces:Boolean, sendAsRefs:Boolean)
        │   ├── SimulateJobResult(sendAsRefs:Boolean)    ← only 1 argument
        │   ├── SimulateBulkResults(type:UInt32, includeTraces:Boolean,
        │   │                       from:UInt64, to:UInt64, minMs:Int64, updateVars:Boolean)
        │   └── SendSimulatedBulkResults(...)
        └── SimulateEventsAndConditions/
            ├── SimulateEvents(eventType:UInt32)          ← 1-60, fires 1 event
            ├── SimulateConditions(eventType:UInt32)      ← 1-60, raises retained condition
            └── SimulateBulkEvents(eventType:UInt32, count:UInt32)
```

Event and condition validation has two layers:
- `specification_tests/test_event_condition_catalog.py` walks every simulator id
  `1..60` by use-case category and verifies each id as a
  `JoiningSystemEventType` and as a retained `JoiningSystemConditionType`.
- `specification_tests/test_joining_system_condition_methods.py` samples standard OPC
  UA condition methods against received `JoiningSystemConditionType`
  notifications: Acknowledge, Confirm, AddComment, Enable/Disable, invalid
  EventId rejection, and ConditionRefresh.

Focused checks against a locally running Debug server:

```bash
python -m pytest specification_tests/test_event_condition_catalog.py specification_tests/test_joining_system_condition_methods.py -q
python -m pytest specification_tests/test_events.py events -q
```

---

## Test Suite Structure

```
IJT_Test_Client/
├── docs/SKILLS.md                ← developer reference for this sub-project
├── conftest.py                   ← all pytest fixtures (session + function scoped)
├── pyproject.toml                ← asyncio_mode=auto, timeout=120, mypy check_untyped_defs=true (+ ruff, coverage, bandit); OPC UA test dirs have [[tool.mypy.overrides]] suppressing asyncua stub false-positives
├── helpers/
│   ├── namespaces.py             ← ALL type IDs and BrowseName constants
│   ├── cu_coverage_report.py     ← pytest plugin for CU coverage JSON
│   ├── counter_obligations.py   ← mapped Increment Counter and Intervention evidence obligations
│   ├── evidence_provider_contract.py ← provider ownership and lifecycle contract; not a fixture implementation
│   ├── method_signature.py       ← NodeSet-derived method InputArguments guards
│   ├── workbook_traceability.py  ← checked-in Test Cases workbook row metadata
│   ├── identifier_utils.py       ← shared identifier conformance helpers
│   ├── node_discovery.py         ← async browse helpers (_browse_refs, find_child_by_browse_name)
│   ├── event_collector.py        ← EventCollector for subscription tests
│   ├── result_collector.py       ← events-primary result delivery
│   ├── result_navigation.py      ← Variant unwrap + ResultContent traversal helpers
│   ├── server_manager.py         ← auto-start simulator if not running
│   ├── cu_evidence_map.py        ← CU evidence kind metadata (structure/method/result/event/workflow/…)
│   ├── target_server_cu_config.py   ← target server CU profile loader and validator
│   ├── target_server_readiness.py   ← readiness/preflight model with typed outcome vocabulary
│   ├── target_server_triggers.py   ← StartSelectedJoiningResultTrigger, ManualResultTrigger, ManualEventTrigger
│   ├── target_server_execution.py  ← canonical preflight/automated run + evidence logic (used by run_all_tests.py)
│   └── runner_plan.py              ← typed immutable RunPlan: resolves phases + endpoint/capabilities precedence once per run_all_tests.py invocation
├── common/                       ← connection + namespace registration checks
├── assets/                       ← asset structure, interfaces, health, counters
├── results/                      ← result management structure + retrieval + simulation
│   └── data_types/               ← ResultMetaData field validation
├── events/                       ← event type hierarchy + simulation
│   └── data_types/
├── joining_process/              ← JoiningProcessManagement structure + methods
├── joint/                        ← JointManagement structure + methods
│                                   The six folders above are older domain suites. The GitHub
│                                   System Tests workflow (integration.yml) runs them together with
│                                   specification_tests/. Default pytest testpaths and
│                                   run_all_tests.py collect only tests/unit and specification_tests/.
│                                   Add new live checks to specification_tests/.
├── specification_tests/          ← Specification tests (24 files: asset, result, event, joining process, joint,
│   │                               identifiers, feedback and IO, Machinery companion checks, OPC UA core checks)
│   ├── test_asset_management.py
│   ├── test_result_access.py
│   ├── test_events.py
│   ├── test_joining_process.py
│   └── test_joint_management.py
├── target_server_cu_profiles/       ← SUT manifests, one file per system under test (placeholder examples)
│   ├── README.md                 ← Manifest usage, commands, privacy rules
│   ├── template.sut.yaml             ← Generated, fully commented template with safe defaults
│   ├── simulator.sut.yaml            ← Generated, placeholder-free manifest for the checked-in simulator
│   ├── controller_remote_start.sut.yaml ← Generated remote-start controller example
│   └── controller_manual_trigger.sut.yaml ← Generated manual trigger example
├── scripts/                      ← report/catalog generators (make_excel_report.py, export_cu_catalog.py, …)
├── tests/
    └── unit/                     ← Pure-logic helper tests (no OPC UA server needed)
        ├── conftest.py           ← SimpleNamespace fixtures for validator inputs
        ├── test_result_validator.py
        ├── test_event_validator.py
        ├── test_method_caller.py
        ├── test_result_collector.py  ← covers ResultCollector + unwrap_result / get_classification / is_partial
        ├── test_result_navigation.py
        ├── test_node_discovery.py
        ├── test_trigger.py
        ├── test_cu_registry.py
        ├── test_namespaces.py
        ├── test_cu_coverage_report.py
        ├── test_method_signature.py
        ├── test_workbook_traceability.py
        ├── test_profile_loader.py
        ├── test_ruff_format_guard.py ← canary: ruff format must not corrupt except (A, B): clauses
        ├── test_cu_evidence_map.py   ← target server CU evidence kind metadata tests
        ├── test_target_server_cu_config.py ← target server profile loader/validator tests
        ├── test_target_server_readiness.py ← readiness/preflight model tests
        ├── test_target_server_triggers.py  ← StartSelectedJoiningResultTrigger, ManualResultTrigger tests
        ├── test_target_server_execution.py ← canonical preflight/automated + evidence logic tests (in-process, no server)
        └── test_runner_plan.py             ← RunPlan resolution: phases, endpoint/capabilities precedence, invalid combos
```

---

## Target Server CU Execution

Target Server CU execution checks an OPC UA IJT server under test (SUT). The SUT
can be the simulator, a product/device server, or another IJT server endpoint.

It uses the same specification suite; the target profile selects applicability,
approved evidence routes and qualification requirements.

### Evidence Kinds

`helpers/cu_evidence_map.py` maps every CU key to an evidence kind and execution flags:

| Kind | Description |
|---|---|
| `structure` | Browse/read address-space; no state changes |
| `method` | Call OPC UA method; may change state |
| `result` | Requires live tightening result |
| `consolidated_result` | Requires batch/sync/job result |
| `event` | Requires live OPC UA event |
| `condition` | Requires retained condition validation |
| `workflow` | Requires joining workflow orchestration |
| `optional_operation` | Gated by CU profile support |
| `negative_path` | Tests invalid/rejected operations |
| `manual` | Requires physical operator/tool action |

### Trigger Modes

| Mode | Adapter class | When to use |
|---|---|---|
| `simulate_methods` | `SimulatorResultTrigger` / `SimulatorEventTrigger` (existing) | A server exposing the simulator helper methods. The helper nodes are located under `JoiningSystem/Simulations` exactly as the default simulator fixtures do; when they are absent the run stops with a configuration error instead of degrading to `ExternalResultTrigger`. |
| `start_selected_joining` | `StartSelectedJoiningResultTrigger` | Target server with OPC UA automation |
| `manual_trigger` | `ManualResultTrigger` | Guided mode prompts for each physical operation and advances on fresh correlated evidence |
| `observe_only` | `ExternalResultTrigger` | Passive evidence; no trigger needed |
| `none` | `ExternalResultTrigger` | No evidence path; dependent CUs blocked |

`triggers.event.mode` and `triggers.condition.mode` are resolved independently; when
only one of them is `simulate_methods` the two adapters are combined so conditions can
be simulated while events are observed (or vice versa).

### Target Server CU Runner Commands

`run_all_tests.py` is the canonical entry point for all Target Server CU runs:

```bash
# Preflight — no state changes, safe for any server:
python run_all_tests.py --preflight-only --profile target_server_cu_profiles/simulator.sut.yaml

# Full validation (Phase 1 + strict preflight + specs + evidence):
python run_all_tests.py --profile target_server_cu_profiles/controller_remote_start.sut.yaml

# Preflight + specs + evidence only, skipping Phase 1:
python run_all_tests.py --phase2 --profile target_server_cu_profiles/controller_remote_start.sut.yaml

# Guided physical-trigger run using the shared scenario preset:
python run_all_tests.py --phase2 --profile target_server_cu_profiles/controller_manual_trigger.sut.yaml --endpoint opc.tcp://<host>:40451 --mode guided --verbose --spec-tests-timeout 3600

# Remote-start run using its shared scenario preset:
python run_all_tests.py --phase2 --profile target_server_cu_profiles/controller_remote_start.sut.yaml --endpoint opc.tcp://<host>:40451 --spec-tests-timeout 3600

# Override endpoint (suppresses simulator auto-launch):
python run_all_tests.py --preflight-only --profile target_server_cu_profiles/template.sut.yaml --endpoint opc.tcp://10.0.0.1:40451
```

For a manual-trigger run, the console prompt identifies the Tool, process,
expected result classification, and operation index. Perform the physical
trigger when prompted. No Enter key is needed afterward because the workflow
advances on a fresh correlated result. See the [Target Server CU Guide](TARGET_SERVER_CU_GUIDE.md#choose-and-run-a-shared-scenario-preset)
for shared-preset use, runtime endpoint overrides, preflight, and the limited
cases where a local manifest is needed.

Preflight is always strict: a profile with a blocking configuration issue
(including an unresolved/placeholder endpoint) fails the run — it is never
silently downgraded to the simulator. `--target-server-profile` remains a
deprecated alias for `--profile`; `--target-server-preflight-strict` is
accepted but no longer needed (preflight is always strict now).

### Outcome Vocabulary

Stable reason codes used in preflight reports, CU evidence, and skip reasons:

| Code | Meaning |
|---|---|
| `passed` | All preconditions met |
| `blocked` | Valid config but server-under-test precondition unmet |
| `failed` | Hard check error |
| `unsupported` | CU not supported per profile |
| `manual_required` | Physical operator action needed |
| `claim_mismatch` | Profile claims support but address space disagrees |
| `configuration_error` | YAML invalid or inconsistent |
| `cu_unreviewed` | New catalogue CU has no explicit declaration, its tests remain disabled and untested |

<a id="sanitization-rules-for-committed-profiles"></a>

### Privacy Rules for Committed Profiles

Target Server CU profiles may **not** contain:
- Real IP addresses or hostnames
- Real `ProductInstanceUri` serial numbers
- Real joining process IDs or vendor names
- Operator credentials or authentication tokens

Use placeholders like `opc.tcp://<target-server-host>:40451` in committed examples.
Keep real profiles in ignored local files. Remove private details before
sharing or committing an example.

### Manifest Integrity During Tests

`pytest_configure` freezes the selected manifest path and actual-byte hash.
It verifies a supplied `OPCUA_TARGET_MANIFEST_SHA256`, or captures a startup
hash when absent. Setup checks before each test and the direct UANode guard
check the immutable session snapshot. Physical workflow selection and known
state-changing method helpers also check the reviewed file before calls.
An edit or unreadable file produces `blocked / manifest_changed`, not evidence
of a passing workflow. A session-created hash is released at shutdown without
removing a different caller's hash. This is not physical-action approval or
an atomic controller lock.

Only an excluded primary `requires_cu` adds `ijt_scope_excluded=true`.
An excluded `requires_dependency_cu` prevents that test but leaves its primary
CU untested, so a required dependency cannot disappear from qualification.

Local comment refresh rejects edited or unmatched schema markers. Marker-like
text inside YAML strings remains data. Keep owner notes outside marked blocks,
and keep run dates and previous results in reports rather than current YAML
guidance.

### Generated SUT Contract

Field descriptions, defaults and preset values are maintained in
**helpers/sut_manifest.py**. Update this source, regenerate all tracked SUTs
and the field reference, then run the read-only `--check`.
Use `--format-local` for common comments, field order, spacing and mapping-list
style in an ignored copy. It preserves scalar text, action order and owner
notes. `--check-local FILE` detects local comment or layout drift without saving.
Label installation notes with `# Local note:`.

Generated examples use `capability_claims.cu_scope_policy: explicit`.
Missing new catalogue rows are unreviewed, not unsupported. Existing approved
tests remain runnable, but primary or dependency tests requiring an unreviewed
CU are skipped as `untested / cu_unreviewed`. Reports retain earlier evidence
and mark newer-catalogue qualification INCOMPLETE, with exit code 6.
`declaration_state: declared` describes scope, not independent approval.
Older manifests default to inherited profile/facet behaviour.

`--complete-local-cus` freezes an older inherited table's current scope without
changing execution settings. For an explicit table it never fills new rows
with guessed statuses. Comment/layout failures belong to offline quality
checks, they do not block valid approved runtime tests. Invalid configuration
and mid-run file changes still block execution.

The pre-commit contract hook and existing CI unit tests protect tracked
artifacts. Ignored profiles need their separate local check. Required
branch-protection settings remain a repository-admin responsibility.

### Key Fixtures (conftest.py)
| Fixture | Scope | Description |
|---------|-------|-------------|
| `managed_server` | session | Ensures server is running (auto-launch or skip) |
| `session_client` | session | Read-only shared asyncua Client |
| `ns_indices` | session | Dict of URI → runtime namespace index |
| `joining_system` | session | JoiningSystem node (found by TypeDefinition) |
| `result_management` | session | ResultManagement AddIn |
| `simulate_results_folder` | session | `Simulations/SimulateResults/` node |
| `simulate_events_folder` | session | `Simulations/SimulateEventsAndConditions/` node |
| `opcua_client` | **module** | One connection shared across all tests in a file — avoids per-test OPC UA handshake overhead |
| `subscription_client` | **function** | Isolated Target Server subscription client per test, shared module client for the simulator |
| `_guard_direct_target_method_calls` | **function**, autouse | Checks manifest integrity before direct UANode calls and prevents unauthorized Target Server state changes |

> **Note**: `tests/unit/` fixtures use `SimpleNamespace` — no OPC UA connection required. All unit tests run offline and collect instantly.

---

## Core Design Patterns

### Shared asyncua session and generated-type policy

All Test Client fixtures use the repository-wide session policy. The
session-scoped client loads IJT structures exactly once through modern
`load_data_type_definitions()`; module-scoped method and subscription clients
reuse the globally registered generated classes. Never restore deprecated
`load_type_definitions()` calls or swallow modern loader failures.

The shared compatibility adapter preserves
`Annotated[..., "AllowSubtypes"]` metadata required to select the correct
subtype codec. Abstract numeric subtype fields are encoded/decoded as Variants, while
structured subtype fields remain ExtensionObjects. Root regression tests cover
both binary round trips, and live coverage includes `SignalDataType`,
`ResultDataType`, and RequestedResult payloads.

### ResultCollector — events-primary result delivery
```python
from helpers.result_collector import ResultCollector

async with ResultCollector(client, ns_indices, is_simulator=True) as rc:
    # Trigger a result via SimulateSingleResult or external trigger
    await trigger(...)
    result = await rc.collect_single()  # SINGLE_RESULT (Classification=1)
    result = await rc.collect_combined(cls)  # SYNC/BATCH/JOB/etc.
    result = await rc.collect_partial(cls)  # IsPartial=True result
    result = await rc.collect_job()  # JOB_RESULT
# result is None on timeout; test should skip in that case
```

Prefer this over `GetLatestResult`/`GetResultById` in specification tests — events are the primary delivery path per the IJT specification.

### OpcUa_Uncertain — method call business-logic response
```python
# Uncertain is a VALID server response (IJT §7.4: business-logic failure, NOT transport failure).
# asyncua raises UaStatusCodeError for Uncertain — output arguments ARE readable.
# Always include "Uncertain" in skip-condition checks alongside Bad* variants:
except ua.UaError as exc:
    err_str = str(exc)
    if any(s in err_str for s in ("BadNotSupported", "BadNothingToDo", "BadArgumentsMissing", "Uncertain")):
        pytest.skip(f"Method returned {err_str} — skipping")
    pytest.fail(f"Unexpected error: {err_str}")
```

### Safe browsing (always use — never `get_children()`)
```python
from helpers.node_discovery import _browse_refs, _node_from_ref, find_child_by_browse_name

refs = await _browse_refs(node, timeout=15.0)  # list of ReferenceDescription
child = await find_child_by_browse_name(node, "Name", ns_index)
```

### Method call with timeout
```python
result = await asyncio.wait_for(
    node.call_method(method.nodeid, ua.Variant(5000, ua.VariantType.Int32)),
    timeout=15,
)
```

### Triggering a simulation (correct path)
```python
sf = opcua_client.get_node(simulate_results_folder.nodeid)
method = await find_child_by_browse_name(sf, BN.SIMULATE_SINGLE_RESULT, ns_app)
await asyncio.wait_for(
    sf.call_method(
        method.nodeid,
        ua.Variant(ResultType.ONE_STEP_OK_RESULT, ua.VariantType.UInt32),
        ua.Variant(True, ua.VariantType.Boolean),  # include_traces = True
    ),
    timeout=15,
)
```

### Event subscription (two-client rule)
```python
# Always use separate clients: subscription_client receives, opcua_client triggers
async with EventCollector(subscription_client) as collector:
    await collector.subscribe(subscription_client.nodes.server, [event_type_node])
    await _call(opcua_client_node, method, ...)
    events = await collector.collect(count=1, timeout_s=20.0)
assert len(events) >= 1
```

---

## When to Skip vs Fail

| Situation | What to do |
|-----------|-----------|
| Feature is optional and not present | `pytest.skip(...)` |
| Server behaves differently from spec (documented deviation) | `pytest.skip("known deviation: ...")` |
| Feature is mandatory and missing | `pytest.fail(...)` |
| Feature is present but returns wrong data | `assert ...` |
| Method call fails (not "absent" — method node found but call errored) | `pytest.fail(...)` — not skip |
| Method returns `OpcUa_Uncertain` (IJT §7.4 business-logic response) | `pytest.skip(...)` — Uncertain is a valid domain-level response; output args are readable |
| Timing race — GetLatestResult returns stale result (retry exhausted, real server) | `pytest.fail(...)` — real server must store triggered result within retry window |
| Timing race — retry exhausted on simulator (known limitation) | `return None` from helper → caller does `pytest.skip(...)` |

Skip reasons must name the actual missing capability or precondition. Avoid generic text like
`No condition event received` or `RequestResults raised ua.UaError`; include the event source,
method name, and actual exception/status so CI skip summaries are diagnostic.
Unsupported CU/optional-method skips keep the trailing `NOT SUPPORTED` marker in
raw pytest reasons for classification, but runner summaries and reports display
the cleaner form, for example `Method 'SendJoiningProcess' is not supported`.
Use `helpers.skip_reasons.skip_not_supported(...)`,
`skip_feature_not_supported(...)`, `skip_blocked(...)`,
`skip_accepted_policy(...)`, or `skip_environment(...)` instead of
hand-written generic text. JUnit summary normalization accepts direct
`Not Supported` messages for compatibility, but new skip sites should use the
helper APIs.
`JoiningSystemConditionType` Not Supported wording is reserved for servers or
packages that do not expose retained Acknowledgeable Conditions. It must not
imply that `JoiningSystemEventType` ConditionClass fields are unsupported. When
`SimulateConditions` is present, condition tests should use that trigger and
validate the received condition `NodeId` plus `EventId` method flow.

### GetLatestResult Return Convention
`GetLatestResult` returns **three** output arguments: `[ResultHandle: UInt32, Result: ResultDataType, Error: Int32]`.

- **Always use index 1**: `raw[1]` for the actual result data
- `raw[0]` is the integer handle — useless for data inspection
- `raw[2]` is the Error code (0 = success)
- Applies everywhere: `_trigger_and_get_result`, `_trigger_and_get_combined_result`, `_get_result_with_traces`

### Timing Race Retry Pattern
After triggering a result, GetLatestResult may return a stale result from a prior test.
Use a retry loop — do NOT skip immediately:

```python
_GLR_RETRY_MAX = 4
_GLR_RETRY_SLEEP_S = 2.0

for attempt in range(_GLR_RETRY_MAX):
    raw = await asyncio.wait_for(rm.call_method(...), timeout=...)
    result_data = raw[1] if isinstance(raw, (list, tuple)) and len(raw) > 1 else raw
    if result_data is not None and is_stale(result_data):
        if attempt < _GLR_RETRY_MAX - 1:
            await asyncio.sleep(_GLR_RETRY_SLEEP_S)
            continue
        # Retry exhausted — known simulator limitation (combined results not visible via GLR).
        # Return None so callers skip. For real servers the correct result appears within the window.
        logger.warning("GetLatestResult still returning stale result after %d retries — returning None", _GLR_RETRY_MAX)
        return None
    break
return result_data
```

All callers must guard: `if result_data is None: pytest.skip(...)`.

Use this retry pattern only in standalone GetLatestResult-specific tests in
`test_result_access.py`. Result specification tests should prefer
`ResultCollector`.

---

## Custom Trigger Adapter (for Real Target Servers)

For servers that cannot simulate their own results, implement a trigger adapter:

```python
# custom_server/trigger.py
from helpers.trigger import ResultTrigger, TriggerOutcome, ResultType


class CustomServerTrigger(ResultTrigger):
    async def trigger_single(self, result_type: ResultType, include_traces=False):
        await self._api.run_program(result_type.value)
        return TriggerOutcome(triggered=True, method="api.run_program")
```

Register it before running:

```bash
export OPCUA_TRIGGER_CLASS=custom_server.trigger.CustomServerTrigger
pytest specification_tests/
```

All tests call `result_trigger.trigger_single(...)` and skip gracefully if no trigger is available.

---

## Interface Placement Rules (from NodeSet files)

| Node | Interface | Namespace | Local ID |
|------|-----------|-----------|----------|
| Asset instance | `IControllerType` / `IToolType` / etc. | IJT Base | 1003–1031 |
| Asset instance | `IJoiningSystemAssetType` (base) | IJT Base | 1002 |
| **Identification** | `IJoiningAdditionalInformationType` | IJT Base | **1017** |
| **Tool/Parameters** | `ITighteningToolParametersType` | IJT Tightening | **1003** |
| Other Parameters | *(no additional interface)* | — | — |

---

## BrowseName → Defining Namespace Quick Reference

| BrowseName | Defining NS | Constant |
|-----------|-------------|---------|
| Identification, MethodSet, OperationCounters | DI | `NS_DI` |
| AssetId, ComponentName, Location | AMB | `NS_AMB` |
| LifetimeCounters, MachineryBuildingBlocks | Machinery | `NS_MACHINERY` |
| Health, Parameters, AssetManagement, Assets | IJT Base | `NS_IJT_BASE` |
| ResultManagement, GetLatestResult, GetResultById, GetResultIdListFiltered, ReleaseResultHandle, Results | Machinery/Result | `NS_MACH_RESULT` |
| RequestResults, RequestUnacknowledgedResults | IJT Base | `NS_IJT_BASE` — ⚠️ exception: these two methods are defined in IJT Base NodeSet (ns=1;i=7074, ns=1;i=7092), NOT in Machinery/Result |
| RequestedResult variable | App | `NS_APP` — registered by server with `NAMESPACE_INDEX_TIGHTENING_SERVER` = `urn:AtlasCopco:IJT:Tightening:Server/` |
| SimulateSingleResult, Simulations, SimulateResults | App | `NS_APP` |

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `OPCUA_SERVER_URL` | `opc.tcp://localhost:40451` | OPC UA server endpoint URL |
| `OPCUA_SIMULATOR_EXE` | (none) | Path to simulator binary for auto-launch |
| `OPCUA_STARTUP_TIMEOUT_SEC` | `30` | Seconds to wait for server OPC UA readiness |
| `SKIP_VENV_INSTALL` | (none) | Set to `1` to skip locked dependency synchronization in an already prepared environment |


### Server Auto-Launch & Port Isolation

This client's test runner auto-launches a dedicated server instance on port **40462** (copy-and-patch
mechanism — copies the binary, patches `server_configuration.json`, and manages the full lifecycle).
Port 40451 is never used by this test runner.
GitHub integration uses the root `scripts/start_server_on_port.py` launcher,
which keeps the copied simulator under a short `RUNNER_TEMP/ijt-sim` root.

For the full port assignment table, auto-launch mechanics, and venv rationale, see
[`docs/TEST_TIERS.md`](../../../../docs/TEST_TIERS.md).

---

## Writing New Specification Tests

### Passing ProductInstanceUri to counter/method calls

Several IJT methods require a `ProductInstanceUri` (String) argument. Read it from the address space — do not hardcode it:

```python
from helpers.node_discovery import read_tool_product_instance_uri

ns_di = ns_indices.get(NS_DI)
ns_app = ns_indices.get(NS_APP)
pi_uri = await read_tool_product_instance_uri(opcua_client, ns_ijt, ns_di or 0, ns_app)
# pi_uri = "" when no tools configured — still a valid argument to pass
result = await call_method(jpm, method_node, ua.Variant(pi_uri, ua.VariantType.String), ...)
```

Do not reject a `ProductInstanceUri` only because it lacks an `urn:`, `http://`,
or `https://` scheme. Some conforming deployments use a manufacturer URI plus
an implementation-specific suffix. Test the value as a non-empty String when the
property is present, then pass the server's actual value to methods that require
it.

Methods that require PIU include Asset operation methods, Identifier methods,
I/O methods, JoiningProcess methods, and JointManagement methods. Result access
methods under Machinery/Result do not take PIU.

For Method Input Argument tests, keep the asset category applicable to the
method. Identifier methods operate in the Tool's joining context, so use a Tool
PIU for positive `GetIdentifiers` probes. Use Tool-specific methods such as
`EnableAsset` only with a Tool PIU for positive tests; calling one with a valid
Controller PIU belongs to a non-applicable-asset negative case and must not be
treated as a positive PIU check.

### EntityType Enum — v100 Values (CRITICAL)

The `EntityType` field in `EntityDataType` entries inside `AssociatedEntities[]` uses **v100 values (0–42)**. Old v1.01 values (PROGRAM=1, BATCH=3) are completely wrong.

| Value | Constant | Used for |
|-------|----------|---------|
| 26 | JOINING_PROCESS | Generic fallback — spec allows if no specific classification; **current OPC UA server does NOT use this value** |
| 27 | PROGRAM | Single Result JoiningProcessId (links to a Joining Program) |
| 28 | JOB | Job Result JoiningProcessId (links to a Joining Job) |
| 29 | BATCH | Batch Result JoiningProcessId (links to a Joining Batch) |

```python
_JOINING_PROCESS_ENTITY_TYPES = frozenset({26, 27, 28, 29})
_VALID_ENTITY_TYPES = set(range(43))  # 0..42 inclusive
```

### JoiningProcessId — Not a Direct Field

`JoiningProcessId` does **NOT** exist as a direct field on `JointDataType` or `ResultMetaDataType`.
It lives in `AssociatedEntities[i].EntityId` where `EntityType in {26, 27, 28, 29}`:

```python
joining_process_id = None
for ent in getattr(result_meta, "AssociatedEntities", []) or []:
    if getattr(ent, "EntityType", -1) in _JOINING_PROCESS_ENTITY_TYPES:
        joining_process_id = ent.EntityId
        break
```

### Variant Unwrap — ResultContent Items

`ResultDataType.ResultContent` is a `List[ua.Variant]`. Each element must be unwrapped before
accessing fields like `OverallResultValues`, `StepResults`, `Trace`:

```python
for jr in result_data.ResultContent or []:
    jr = getattr(jr, "Value", jr)  # unwrap ua.Variant wrapper
    # Now jr is JoiningResultDataType — access fields directly
    overall = getattr(jr, "OverallResultValues", []) or []
    trace = getattr(jr, "Trace", None)
```

Skipping this unwrap means all field accesses return `None` — the test silently passes but validates nothing.

**Nested Variant unwrap** — `asyncua` also wraps nested structures inside `ua.Variant`.
`EngineeringUnits` and all nested ExtensionObject list elements need the same treatment,
including `OverallResultValues`, `StepResults`, `StepResultValues`, `StepTraces`,
`StepTraceContent`, `ReportedValues`, `Errors`, `AssociatedEntities`, and `References`:

```python
eu = getattr(jr, "EngineeringUnits", None)
eu = getattr(eu, "Value", eu)  # unwrap nested Variant
unit_id = getattr(eu, "UnitId", None)

for v in getattr(jr, "OverallResultValues", []) or []:
    v = getattr(v, "Value", v)  # unwrap nested Variant
    tag = getattr(v, "ValueTag", None)

for step in getattr(jr, "StepResults", []) or []:
    step = getattr(step, "Value", step)  # unwrap nested Variant
    for sv in getattr(step, "StepResultValues", []) or []:
        sv = getattr(sv, "Value", sv)  # unwrap nested Variant

for error in getattr(jr, "Errors", []) or []:
    error = getattr(error, "Value", error)
```

Missing the nested unwrap causes field access to fail with `AttributeError`
on the `Variant` wrapper object. Apply this pattern at **every** nesting level.

### EUInformation Field Name — `.UnitId` not `.Identifier`

asyncua's `EUInformation` type exposes `UnitId` (Int32), NOT `Identifier`.
All EU validation code must use `eu.UnitId` or `getattr(eu, "UnitId", None)`.

### Identifier Methods — Prefer `SendIdentifiers`

`SendIdentifiers` is the primary/recommended identifier method. It takes:

```
SendIdentifiers(ProductInstanceUri: String, EntityList: EntityDataType[])
```

Use structured `EntityDataType` entries for new positive coverage. Test IDs should be unique
and asserted exactly through `GetIdentifiers` or result `AssociatedEntities`. For persistence
checks, read and pass a real Tool `ProductInstanceUri` with `read_tool_product_instance_uri()`;
an empty PIU is accepted by the simulator but intentionally stores nothing, so it must not be
used when asserting identifier propagation.

Default structured identifier test data should model a VIN, the common joining-domain
external identifier: `Name="VIN"`, `Description="Vehicle Identification Number"`,
`EntityType=VEHICLE (20)`, `IsExternal=True`, `EntityId=<actual VIN value>`, and an empty
`EntityOriginId`. Use `helpers.identifier_utils.make_test_vin()` for unique VIN-like values.

`SendTextIdentifiers` is the legacy compatibility path. Keep coverage for it, but do not replace
`SendIdentifiers` coverage with text-only tests.

`ResetIdentifiers` has a required 4-argument signature:

```
ResetIdentifiers(ProductInstanceUri: String, IdentifierList: String[], ResetAll: Boolean, ResetLatest: Boolean)
```

Pass `IdentifierList` as a string array, not an `ExtensionObject` array.

### ResultManagement → Results Folder Structure

```
ResultManagement
├── Results/              (folder)
│   ├── Result            (variable — live/latest result, updated on every tightening)
│   └── RequestedResult   (variable — stored/historical, updated only by RequestResults)
├── GetLatestResult       (method)
├── GetResultById         (method)
├── RequestResults        (method — IJT Base)
└── ...
```

Both `Result` and `RequestedResult` carry the same `ResultDataType` payload.
The difference: `Result` reflects the live tightening outcome; `RequestedResult`
is populated only when `RequestResults` or `RequestUnacknowledgedResults` is called
(stored/historical lookup). The corresponding event is `RequestedResultEventType`.

### Result Access Method Signatures (Machinery/Result spec — NO ProductInstanceUri)

```
GetLatestResult(Timeout: Int32) → [ResultHandle: UInt32, Result: ResultDataType, Error: Int32]
GetResultById(ResultId: TrimmedString, Timeout: Int32) → [ResultHandle: UInt32, Result: ResultDataType, Error: Int32]
GetResultIdListFiltered(Filter: ContentFilter, OrderedBy: RelativePath[], MaxResults: UInt32, Timeout: Int32) → [ResultHandle: UInt32, ResultIdList: TrimmedString[], Error: Int32]
```

There is no generic `GetResult` method in the current model. These result access
methods come from **Machinery/Result** (NS_MACH_RESULT), NOT from IJT Base. They
have **no ProductInstanceUri argument**.
`RequestResults` and `RequestUnacknowledgedResults` come from IJT Base (NS_IJT_BASE) and have different signatures:

```
RequestResults(
  FromSequenceNumber: UInt64,
  ToSequenceNumber: UInt64,
  FromTime: DateTime,
  ToTime: DateTime,
  RequestedMinimumDurationBetweenResults: Duration,
) → [RevisedMinimumDurationBetweenResults: Duration, Status: Int64, StatusMessage: LocalizedText]

RequestUnacknowledgedResults(
  MaxResults: UInt32,
  RequestedMinimumDurationBetweenResults: Duration,
) → [RevisedMinimumDurationBetweenResults: Duration, UnacknowledgedResultCount: UInt32, Status: Int64, StatusMessage: LocalizedText]
```
