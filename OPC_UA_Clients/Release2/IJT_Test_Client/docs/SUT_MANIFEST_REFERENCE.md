# SUT Manifest Field Reference

<!-- GENERATED FILE - do not edit by hand. -->
<!-- Regenerate: python scripts/generate_sut_manifest_docs.py -->
<!-- Check drift: python scripts/generate_sut_manifest_docs.py --check -->

One System Under Test is described by exactly one `*.sut.yaml` manifest (schema version 1). It replaces the previous paired `*.profile.yaml` + `*.capabilities.yaml` files.

Rules that the loader enforces:

- A manifest never contains a secret. Reference a local credentials file or environment variable names.
- Capability claims are authoritative. Discovery observations never silently change them.
- Scoring defaults to strict claimed scope.
- `<placeholder>` values must be replaced before an external (non-simulator) run.
- Schema defaults describe omitted fields, not a requirement that every preset use identical values.
- Capability definitions in `profiles/` are not SUT manifests or physical-action approvals.

Outcomes in the final report use the canonical vocabulary (Passed, Failed, Not Supported, Blocked, Not Tested, Inconclusive). This client reports observations only and makes no OPC Foundation certification claim.

## Fields

| Field | Type | Required | Default | Allowed values | Description |
|---|---|:---:|---|---|---|
| `schema_version` | int | Yes | `1` | - | Manifest schema version. Must be 1 for this release. |
| `name` | str | Yes | `''` | - | Human-readable SUT name used in reports. |
| `description` | str | No | `''` | - | Short description of this SUT and its scope. |
| `lifecycle.mode` | str | Yes | `external` | `auto_simulator`, `external` | auto_simulator: the runner launches the built-in simulator. external: the SUT is started and owned outside this tool. |
| `lifecycle.startup_timeout_seconds` | number | No | `60.0` | - | How long to wait for an auto-launched simulator to accept connections. |
| `connection.endpoint` | str | No | `''` | - | OPC UA endpoint URL of the SUT. Required for external lifecycle runs. |
| `connection.security_mode` | str | No | `None` | `None`, `Sign`, `SignAndEncrypt` | OPC UA message security mode. |
| `connection.security_policy` | str | No | `None` | `Aes128_Sha256_RsaOaep`, `Aes256_Sha256_RsaPss`, `Basic256Sha256`, `None` | OPC UA security policy. |
| `connection.client_certificate_path` | str | No | `''` | - | Path to the client application certificate (DER/PEM). |
| `connection.client_private_key_path` | str | No | `''` | - | Path to the client private key. Never inline key material here. Reference only - never a secret value. |
| `connection.server_certificate_path` | str | No | `''` | - | Path to the expected server certificate, when pinned. |
| `connection.trust_store_path` | str | No | `''` | - | Directory holding trusted issuer/peer certificates. |
| `connection.expected_server.application_name` | str | No | `''` | - | Expected ApplicationName. Empty disables the check. |
| `connection.expected_server.application_version` | str | No | `''` | - | Expected application version. Empty disables the check. |
| `connection.expected_server.warn_only_on_version_drift` | bool | No | `true` | - | Warn instead of failing when the version differs. |
| `authentication.source` | str | Yes | `anonymous` | `anonymous`, `environment`, `file`, `prompt` | anonymous: no user identity. prompt: ask the operator at run time. file: read a local, git-ignored credentials file. environment: read environment/CI secret variables. |
| `authentication.username` | str | No | `''` | - | Non-secret user name. Leave empty for anonymous or prompt. |
| `authentication.credentials_file` | str | No | `''` | - | Path to a local credentials file (git-ignored). Required when source is 'file'. Reference only - never a secret value. |
| `authentication.username_env_var` | str | No | `''` | - | Environment variable holding the user name. Used when source is 'environment'. Reference only - never a secret value. |
| `authentication.password_env_var` | str | No | `''` | - | Environment variable holding the password. Required when source is 'environment'. Reference only - never a secret value. |
| `capability_claims.active_profile` | str | No | `full_specification_coverage` | - | Capability bundle used by inherit. With explicit, only the reviewed CU rows define scope. |
| `capability_claims.supported_facets` | list of strings | No | `[]` | - | Additional facet groups used by inherit. With explicit, these do not add CU claims. |
| `capability_claims.cu_scope_policy` | str | No | `inherit` | `explicit`, `inherit` | explicit uses only the CU rows below. New catalogue entries remain unreviewed and disabled until an owner adds a declaration. Approved tests can continue, but newer catalogue coverage is incomplete. inherit preserves older partial manifests by using the profile and facets for missing rows. Permissions remain separate from support declarations. |
| `capability_claims.cu_overrides` | mapping | No | `{}` | `manual_required`, `supported`, `unsupported` | Per-CU support declarations. supported requires passing test evidence. unsupported removes that CU from this profile's declared scope. manual_required still needs evidence after an operator action. Missing entries follow cu_scope_policy. With explicit, a missing row is unreviewed, not unsupported. Edit reviewed rows to change scope. Do not change declarations just to obtain PASS. |
| `capability_claims.claims_are_authoritative` | bool | No | `true` | - | Keep true: manifest claims win over discovery observations. |
| `capability_claims.allow_discovery_to_relax_claims` | bool | No | `false` | - | Keep false: discovery must not silently downgrade a claim to unsupported. |
| `workflows.approved` | list of strings | No | `[]` | - | Workflow names approved for this SUT (e.g. remote_start_multi_operation_job, counter_intervention, remote_abort_job, remote_reset_job). |
| `workflows.max_start_invocations` | int | No | `6` | - | Maximum accepted StartSelectedJoining RPC calls, or prompted physical operator actions in manual-trigger mode, for a multi-operation compound process (Job/Batch/Sync) before stopping. Program processes are always capped at 1 operation. Execution exits early when the selected process's own terminal completed result arrives. |
| `workflows.allow_discovered_processes` | bool | No | `false` | - | Explicitly approve compatible processes returned by live discovery as workflow candidates. Does not authorize methods or override exact_match restrictions. False blocks automatic physical selection. |
| `workflows.max_candidates` | int | No | `3` | - | Maximum candidates attempted per workflow. |
| `workflows.max_total_start_invocations` | int | No | `6` | - | Maximum attempted StartSelectedJoining calls, or prompted physical operator actions in manual-trigger mode, across all candidates in one workflow. Failed or uncertain attempts also consume this budget. |
| `workflows.max_start_invocations_by_result_classification` | mapping | No | `{single: 1, batch: 3, sync: 3, job: 6}` | - | Additional operation ceilings keyed by the selected process's terminal result classification, not by a requested child result. In manual-trigger mode these also bound prompted physical actions. These are safety limits, never process sizes. Execution stops INCOMPLETE if the selected parent cannot finish within the smallest applicable classification, workflow and total ceilings. |
| `workflows.consecutive_start_delay_seconds` | number | No | `0.25` | - | Delay in seconds after successful SelectJoiningProcess calls before workflow actuation, and as an event-drain interval between consecutive remote starts or prompted physical operations for compound processes (Job/Batch/Sync). Allows controller state settlement and event drain (default: 0.25s). Queue inspection and this delay reduce extra-start races but cannot eliminate the non-atomic check-to-start window. |
| `workflows.preparation.enabled` | bool | No | `false` | - | Approve automatic ResetJoiningProcess preparation. Reset method permission and destructive-method approval are also required. A fresh correlated RESET InterventionResult must confirm preparation. When disabled, preserve existing scenario prerequisites without a new confirmation-token gate. This setting never authorizes recovery or repetition of an unresolved mutation. |
| `workflows.tool_selector.policy` | str | No | `first_ready` | `discover_unique`, `exact_match`, `first_available`, `first_ready` | Tool selection policy when product_instance_uri is empty. first_ready selects the first Connected and Enabled Tool in deterministic BrowseName/URI order (preferring Tools with configured joining processes when several are ready). first_available selects the first Tool with a ProductInstanceUri regardless of readiness. discover_unique requires a single Tool on the server. exact_match always requires product_instance_uri to be configured. |
| `workflows.tool_selector.product_instance_uri` | str | No | `''` | - | Optional exact Tool ProductInstanceUri override (required when policy is exact_match). Leave empty to discover a Tool according to policy. Do not commit real serial numbers. |
| `workflows.tool_selector.virtual_station_product_instance_uri` | str | No | `''` | - | Optional VirtualStation ProductInstanceUri override for counter-result correlation. Requires a configured Tool ProductInstanceUri when set. Leave empty to auto-discover the VirtualStation from owned joining results or a unique station on the server. The selected process and fresh Intervention references are still required. Never commit real controller identities. |
| `workflows.tool_selector.capability_tags` | list of strings | No | `[]` | - | Tool tags retained in configuration. Current Tool discovery does not filter by these tags. |
| `workflows.process_selector.policy` | str | No | `first_compatible` | `all_compatible`, `exact_match`, `first_available`, `first_compatible`, `first_ready` | Joining process selection policy. Non-exact policies order direct standard-classification matches first and may then try a Job process as bounded evidence for Batch or Sync results. Only a completed requested-classification result proves support. all_compatible tests every ordered candidate, while the other non-exact policies stop after the first proof. exact_match pins an advertised identifier. A result-specific exact selector may intentionally cross process-classification metadata, but still requires result-stream proof. Names and vendor fields never prove capability. |
| `workflows.process_selector.match_by` | str | No | `joining_process_id` | `joining_process_id`, `joining_process_origin_id`, `selection_name` | Exact matching key used when policy is exact_match. JoiningProcessId is the portable default. SelectionName and JoiningProcessOriginId are explicit controller-specific alternatives. A match must identify exactly one current process. |
| `workflows.process_selector.joining_process_id` | str | No | `''` | - | Exact JoiningProcessId. Do not commit real IDs. With automatic discovery, leave it empty to use current advertised IDs. With exact_match, configure the selected key. |
| `workflows.process_selector.joining_process_origin_id` | str | No | `''` | - | Exact JoiningProcessOriginId value when match_by selects it. |
| `workflows.process_selector.selection_name` | str | No | `''` | - | Exact controller-specific SelectionName value when match_by selects it. |
| `workflows.process_selector.identifier_strategy` | str | No | `id_only` | `all_available`, `id_only`, `id_with_origin`, `id_with_selection_name`, `selection_name_only` | Strategy for populating JoiningProcessIdentificationDataType: id_only (default/portable, sends JoiningProcessId only with empty OriginId and SelectionName, recommended for generic profiles), id_with_origin (sends JoiningProcessId and OriginId), id_with_selection_name (sends JoiningProcessId and an advertised SelectionName, use only when the controller needs both), selection_name_only (sends only an advertised SelectionName with empty ID and OriginId, requires a unique live target and never constructs vendor-specific names), all_available (sends all three identifiers, use only when hardware evidence proves all are required). |
| `workflows.process_selector.capability_tags` | list of strings | No | `[]` | - | Optional tags used to narrow process selection. |
| `workflows.expected_results.classification` | str | No | `single` | `any`, `batch`, `intervention`, `job`, `single`, `stitching`, `sync`, `text` | Primary/final result classification. |
| `workflows.expected_results.intermediate_classifications` | list of strings | No | `[]` | - | Result classifications emitted before or alongside the final result. |
| `workflows.expected_results.final_result_required` | bool | No | `true` | - | Require a final result before the workflow counts as complete. |
| `workflows.expected_results.referenced_child_completion_policy` | str | No | `terminal_required` | `partial_allowed`, `terminal_required` | How captured results resolve a referenced child ResultId. terminal_required waits for IsPartial=false. partial_allowed accepts the latest partial update for open or effectively infinite batches. |
| `workflows.expected_results.expected_terminal_result_state` | int | No | `1` | - | Expected ResultState (OPC 40001-101 Machinery Result) for terminal completion: 1 (COMPLETED), 3 (ABORTED), or 4 (FAILED). |
| `workflows.expected_results.expected_abort_result_states` | list of integers | No | `[3]` | - | Accepted terminal ResultState values (OPC 40001-101 Machinery Result) for AbortJoiningProcess workflows: [3] (ABORTED) or [3, 4] when a controller maps aborted sequences to FAILED (4). |
| `workflows.expected_results.reject_ok_evaluation_on_abort` | bool | No | `false` | - | When true, abort workflows reject terminal results evaluated as OK (1). |
| `workflows.expected_results.associated_entities` | list of mappings | No | `[]` | - | Optional SUT entity expectations, not ownership overrides. Each rule has classification (single, batch, job, sync, stitching, intervention, or text), context (any by default, joining, or counter_intervention), and EntityType name lists: required, optional, at_least_one_of. Missing optional types are allowed. Present entries remain validated. Extra types are allowed. Rules supplement specification checks and cannot authorize another physical operation. Empty preserves existing behavior. |
| `workflows.cleanup.policy` | str | No | `best_effort_with_evidence` | `best_effort_with_evidence`, `no_cleanup`, `strict_cleanup` | Cleanup policy after the run. |
| `workflows.cleanup.deselect_process` | bool | No | `true` | - | Deselect the joining process after the run. |
| `workflows.cleanup.reset_identifiers` | bool | No | `false` | - | Reset identifiers after the run. |
| `workflows.evidence_reuse.enabled` | bool | No | `false` | - | Reuse completed matching results for related CU tests within this run. |
| `workflows.evidence_reuse.scope` | str | No | `current_run` | `current_run` | Evidence lifetime. current_run never persists evidence across runner invocations. |
| `triggers.result.mode` | str | No | `none` | `manual_trigger`, `none`, `observe_only`, `simulate_methods`, `start_selected_joining` | Result trigger mode (simulator, remote start, manual operator, or passive). |
| `triggers.result.deselect_after_joining` | bool | No | `false` | - | Deselect the joining process after each joining operation. |
| `triggers.event.mode` | str | No | `observe_only` | `manual_trigger`, `none`, `observe_only`, `simulate_methods`, `workflow_actions` | Event trigger mode. |
| `triggers.event.actions` | mapping | No | `{}` | - | Event CU key to approved workflow name. Used only by workflow_actions mode. |
| `triggers.condition.mode` | str | No | `observe_only` | `manual_trigger`, `none`, `observe_only`, `simulate_methods` | Condition trigger mode. |
| `execution_policy.default_mode` | str | No | `automated` | `automated`, `guided`, `preflight_only` | Execution mode for this SUT. |
| `execution_policy.allow_manual_steps` | bool | No | `false` | - | Allow operator prompts and waits. |
| `execution_policy.precondition_failure_policy` | str | No | `blocked` | `blocked`, `failed`, `skip` | What to do when a claimed CU's runtime preconditions are missing. |
| `execution_policy.method_status_policies` | mapping | No | `{}` | - | Per-method status classification overrides (method BrowseName -> accepted\|warning\|fail). |
| `execution_policy.counter_effects` | list of mappings | No | `[]` | - | Explicit counter-effect scenarios. Every entry has these fields: method is the OPC UA BrowseName. count is a positive limited change. process_policy defaults to exact_match. Opt-in discover_unique resolves exactly one current process of process_classification (single, batch, sync, or job, default job), respecting exact workflow restrictions. It requires allow_discovered_processes and an ID-carrying identifier_strategy. Never retries an attempted mutation. No persistent IDs or vendor names are needed in this mode. match_by selects one exact current-list key (joining_process_id by default, or an explicitly configured joining_process_origin_id or selection_name). identifier_strategy separately controls which identifiers are sent to the method. expected_result_classification optionally requires a partial or final affected-result update that explicitly references the completed InterventionResult. Accepted values are single, batch, sync, job, stitching, intervention, or text. |
| `execution_policy.state_changing_methods.default_policy` | str | No | `require_explicit_opt_in` | `allow_all`, `deny_all`, `require_explicit_opt_in` | Safety default for state-changing method calls. |
| `execution_policy.state_changing_methods.allowed_methods` | list of strings | No | `[]` | - | Safety permissions only: methods explicitly approved for this SUT. This list never creates or enables tests. Workflow approvals and setup are also required. A claimed CU without the required permission remains blocked, not unsupported. |
| `execution_policy.risk_approvals.allow_disable_asset` | bool | No | `false` | - | Allow EnableAsset(false) on a real tool. Tests always restore true. |
| `execution_policy.risk_approvals.enable_asset_policy` | str | No | `when_disabled` | `always`, `when_disabled` | when_disabled: only re-enable when found disabled. always: reassert before every workflow. |
| `execution_policy.risk_approvals.allow_destructive_methods` | bool | No | `false` | - | Allow abort/reset style methods that disturb production state. |
| `execution_policy.risk_approvals.approved_by` | str | No | `''` | - | Who approved these risk settings (name or role). |
| `execution_policy.risk_approvals.approval_reference` | str | No | `''` | - | Change request, ticket, or document reference. |
| `execution_policy.intervention.method` | str | No | `''` | - | Intervention method BrowseName. Must also appear in allowed_methods. |
| `execution_policy.intervention.count` | int | No | `1` | - | Counter value for counter-style intervention methods. |
| `execution_policy.intervention.message` | str | No | `''` | - | Message recorded with the intervention. |
| `execution_policy.intervention.parent_process.match_by` | str | No | `joining_process_id` | `joining_process_id`, `joining_process_origin_id`, `selection_name` | Exact parent-process matching key. |
| `execution_policy.intervention.parent_process.joining_process_id` | str | No | `''` | - | Parent process ID. |
| `execution_policy.intervention.parent_process.joining_process_origin_id` | str | No | `''` | - | Parent process origin ID when match_by selects it. |
| `execution_policy.intervention.parent_process.selection_name` | str | No | `''` | - | Parent process selection name when match_by selects it. |
| `execution_policy.identifier_workflows.enabled` | bool | No | `false` | - | Allow approved identifier workflows to mutate test-owned identifiers. |
| `execution_policy.identifier_workflows.value_policy` | str | No | `run_unique` | `run_unique` | How identifier workflows create collision-safe values. |
| `execution_policy.identifier_workflows.cleanup_policy` | str | No | `selective_test_owned_only` | `selective_test_owned_only` | Cleanup may reset only identifiers created by the current test workflow. |
| `execution_policy.identifier_workflows.allow_reset_all` | bool | No | `false` | - | Allow ResetIdentifiers(ResetAll=True) when reset_all_identifiers is approved in workflows.approved (for baseline reset, dedicated ResetAll verification, and full identifier state reset). |
| `execution_policy.request_results.filter_strategy` | str | No | `sequence_number` | `both`, `sequence_number`, `timestamp` | RequestResults filtering mode: sequence_number (default and preferred), timestamp, or both. Timestamp mode transmits both sequence arguments as zero. Both mode populates all five arguments, but conforming servers use timestamps only when both sequence arguments are zero (OPC 40450-1). |
| `execution_policy.request_results.from_sequence_number` | int | No | `1` | - | Configured inclusive lower sequence bound for sequence_number or both mode (1..UInt64 max). Active result tests adjust the transmitted window when needed to include the result they just triggered. Timestamp mode ignores this setting and transmits 0. |
| `execution_policy.request_results.to_sequence_number` | int | No | `50` | - | Configured inclusive upper sequence bound for sequence_number or both mode (at least from_sequence_number, up to UInt64 max, default: 50, providing a safe 50-result compliance window). Active result tests dynamically shift this window to cover recent history ending at the triggered sequence number. Timestamp mode ignores this setting and transmits 0. |
| `execution_policy.request_results.from_time` | str | No | `'2000-01-01T00:00:00Z'` | - | Inclusive lower timestamp for timestamp or both mode, as ISO 8601. Use Z or an explicit UTC offset. A timestamp without an offset is interpreted as UTC. When both timestamps are valid, from_time must not be later than to_time. Invalid text uses the safe runtime lower default. |
| `execution_policy.request_results.to_time` | str | No | `'9999-01-01T00:00:00Z'` | - | Inclusive upper timestamp for timestamp or both mode, as ISO 8601. Use Z or an explicit UTC offset. A timestamp without an offset is interpreted as UTC. Invalid text uses the safe runtime upper default. Conforming servers ignore both timestamps when sequence bounds are non-zero. |
| `execution_policy.request_results.min_duration_ms` | number | No | `100.0` | - | RequestedMinimumDurationBetweenResults as a finite, non-negative number of milliseconds. It is sent as the OPC UA Duration/Double argument. 100.0 ms is the recommended default interval. |
| `timeouts.passive_observation_seconds` | number | No | `5.0` | - | Budget for evidence the client did not trigger itself (observe_only). |
| `timeouts.active_result_seconds` | number | No | `60.0` | - | Budget for result completion after the client started a joining operation. |
| `timeouts.workflow_seconds` | number | No | `120.0` | - | Budget for a complete workflow, including setup and cleanup. |
| `timeouts.operator_seconds` | number | No | `300.0` | - | Budget for a physical operator action (manual trigger modes). |
| `timeouts.method_call_seconds` | number | No | `15.0` | - | Budget for a single OPC UA method call or read. |
| `scoring.mode` | str | No | `strict_profile` | `acceptance`, `diagnostic`, `strict_profile` | strict_profile: strict claimed scope (default). diagnostic: report everything, no gate. acceptance: zero failed CUs and zero claim mismatches in claimed scope. |
| `scoring.claimed_scope_only` | bool | No | `true` | - | Keep true: score only what this manifest claims. Unclaimed gaps stay informational. |
| `reporting.output_dir` | str | No | `test-results/target-server-cu` | - | Directory for evidence reports, relative to the runner root or absolute. |
| `reporting.sanitize_shared_artifacts` | bool | No | `true` | - | Remove private host names, serial numbers, Tool IDs and process IDs from shared reports. |
| `reporting.keep_local_exact_debug_artifacts` | bool | No | `false` | - | Keep private local debug reports with real names and IDs. Leave false for shared or committed runs. |
| `reporting.redact_fields` | list of strings | No | `[endpoint, product_instance_uri, joining_process_id, serial_number]` | - | Extra field names whose values must be hidden in shared reports. |
| `execution_policy.counter_effects[].method` | str | Yes | `''` | - | Counter method BrowseName. Requires explicit method and workflow approval. |
| `execution_policy.counter_effects[].count` | int | No | `1` | - | Positive limited counter change, called at most once per effect in this run. |
| `execution_policy.counter_effects[].process_policy` | str | No | `exact_match` | `discover_unique`, `exact_match` | exact_match pins a reviewed target. discover_unique requires discovery approval and exactly one current match. |
| `execution_policy.counter_effects[].process_classification` | str | No | `job` | `batch`, `job`, `single`, `sync` | Standard process classification for discover_unique, not proof of result support. |
| `execution_policy.counter_effects[].match_by` | str | No | `joining_process_id` | `joining_process_id`, `joining_process_origin_id`, `selection_name` | Exact matching key used when policy is exact_match. JoiningProcessId is the portable default. SelectionName and JoiningProcessOriginId are explicit controller-specific alternatives. A match must identify exactly one current process. |
| `execution_policy.counter_effects[].joining_process_id` | str | No | `''` | - | Exact JoiningProcessId. Do not commit real IDs. With automatic discovery, leave it empty to use current advertised IDs. With exact_match, configure the selected key. |
| `execution_policy.counter_effects[].joining_process_origin_id` | str | No | `''` | - | Exact JoiningProcessOriginId value when match_by selects it. |
| `execution_policy.counter_effects[].selection_name` | str | No | `''` | - | Exact controller-specific SelectionName value when match_by selects it. |
| `execution_policy.counter_effects[].identifier_strategy` | str | No | `id_only` | `all_available`, `id_only`, `id_with_origin`, `id_with_selection_name`, `selection_name_only` | Strategy for populating JoiningProcessIdentificationDataType: id_only (default/portable, sends JoiningProcessId only with empty OriginId and SelectionName, recommended for generic profiles), id_with_origin (sends JoiningProcessId and OriginId), id_with_selection_name (sends JoiningProcessId and an advertised SelectionName, use only when the controller needs both), selection_name_only (sends only an advertised SelectionName with empty ID and OriginId, requires a unique live target and never constructs vendor-specific names), all_available (sends all three identifiers, use only when hardware evidence proves all are required). |
| `execution_policy.counter_effects[].expected_result_classification` | str | No | `''` | `batch`, `intervention`, `job`, `single`, `stitching`, `sync`, `text` | Require a correlated partial or final affected result referencing the completed InterventionResult. Empty requires only InterventionResult. |
| `execution_policy.counter_effects[].counter_name` | str | No | `''` | - | Exact ResultCounter.Name for delta evidence. Empty requires an otherwise unique counter. |
| `execution_policy.counter_effects[].verify_delta` | bool | No | `false` | - | Qualify one before/after counter experiment and finish its owned process even when the first consumer only tests the method or InterventionResult. Later tests reuse that evidence. Requires expected_result_classification and existing joining-start approvals and ceilings. False preserves method-only requests, while a delta test can still request qualification. |
| `execution_policy.counter_effects[].counter_type` | int | No | `-1` | - | Exact ResultCounter.CounterType for delta evidence. -1 means no type filter, not a protocol counter type. Do not assume a vendor-specific type value. A baseline must resolve exactly one counter. |
| `execution_policy.counter_effects[].expected_terminal_result_state` | int | No | `0` | - | Expected terminal ResultState (1 COMPLETED, 3 ABORTED, or 4 FAILED) for the intervened compound process when counter modification alters final process evaluation (e.g. 4 when bypassing a bolt marks the batch/job NOK). 0 inherits workflows.expected_results.expected_terminal_result_state. |
| `workflows.expected_results.associated_entities[].classification` | str | Yes | `''` | `batch`, `intervention`, `job`, `single`, `stitching`, `sync`, `text` | Result classification to which this rule applies. |
| `workflows.expected_results.associated_entities[].context` | str | No | `any` | `any`, `counter_intervention`, `joining` | Workflow context for this rule. any applies in both contexts. |
| `workflows.expected_results.associated_entities[].required` | list of strings | No | `[]` | - | Standard EntityType names that must be present with non-empty EntityIds. |
| `workflows.expected_results.associated_entities[].optional` | list of strings | No | `[]` | - | Standard EntityType names allowed to be absent. Present entries remain validated. |
| `workflows.expected_results.associated_entities[].at_least_one_of` | list of strings | No | `[]` | - | Require at least one listed standard EntityType. Empty adds no requirement. |

## Built-in presets

Presets are code, not companion files. They seed generation of the committed examples. Each run supplies exactly one manifest.

| Preset | Name | Lifecycle | Result trigger |
|---|---|---|---|
| `template` | Template SUT | `external` | `none` |
| `simulator` | OPC UA IJT Server Simulator | `auto_simulator` | `simulate_methods` |
| `remote_start_multi_operation` | Remote Start Multi-Operation Job | `external` | `start_selected_joining` |
| `manual_trigger` | Generic manually triggered controller | `external` | `manual_trigger` |
