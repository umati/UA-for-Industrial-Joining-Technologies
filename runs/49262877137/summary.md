## IJT OPC UA — System Tests

> ❌ **5 / 7 Jobs Failed &nbsp;·&nbsp; 2 Passed**
> **Branch:** `main` &nbsp;·&nbsp; **Commit:** `15c6e961` &nbsp;·&nbsp; **Run:** [#1209](https://github.com/umati/UA-for-Industrial-Joining-Technologies/actions/runs/49262877137)

> Full report below: [Outcome](#system-outcome-overview) · [Test Results](#system-test-results) · [CUs Needing Review](#system-cus-needing-review) · [Specification Test Report](#system-test-client-specification-test-report) · [Components](#system-component-test-results) · [Specification Test Suites](#system-specification-test-suites) · [Diagnostics](#system-skip-details) · [Performance](#system-performance-benchmarks) · [Artifacts](#system-artifacts-and-drilldown)

---

<a id="system-outcome-overview"></a>

### 📊 Test Outcome Overview

> ⚠️ **Status:** 5 Failed Jobs &nbsp;·&nbsp; 3 Baseline Warnings &nbsp;·&nbsp; 0 Skip-Policy Failures &nbsp;·&nbsp; 0 Artifact Warnings

| 🚦  | Outcome | Count |
| :-: | :------ | ----: |
| ✅  | Passed  |   395 |
| ❌  | Failed  |     0 |
| ⏭️  | Skipped |    26 |
| 🧮  | Total   |   421 |
| 🛠️  | Jobs    | 2 / 7 |

---

<a id="system-test-results"></a>

### 🧪 Test Results — 9 suites

| 🚦 | Suite | Result | Test Results |
|:--:|:------|:-------|:-------------|
| ✅ | OPC UA Server Docker smoke | Success | &bull; ✅&nbsp;Passed: 10<br>&bull; ⏭️&nbsp;Skipped: 0 |
| 🚫 | Web Client Docker tests | Cancelled | &bull; Python<br>&nbsp;&nbsp;&bull; Not Reported<br>&bull; JavaScript<br>&nbsp;&nbsp;&bull; Not Reported |
| 🚫 | Test Client specification tests | Cancelled | &bull; ✅&nbsp;Passed: 318<br>&bull; ⏭️&nbsp;Skipped: 26 |
| 🚫 | Web Client live suites | Cancelled | &bull; ✅&nbsp;Passed: 39<br>&bull; ⏭️&nbsp;Skipped: 0 |
| 🚫 | Browser E2E suites | Cancelled | &bull; Not Reported |
| ✅ | Console Client live | Success | &bull; ✅&nbsp;Passed: 18<br>&bull; ⏭️&nbsp;Skipped: 0 |
| ⏭️ | Console Client OPC UA security | Skipped | &bull; Not Reported |
| 🚫 | C# Client live | Cancelled | &bull; ✅&nbsp;Passed: 0<br>&bull; ⏭️&nbsp;Skipped: 0 |
| ⏭️ | C# Client OPC UA security | Skipped | &bull; Not Reported |

---

<a id="system-test-client-specification-test-report"></a>

## IJT Specification Test Report

🟢 **Passed** · **0 action items** · **Validation 49.0% (48/98)** · **Server support 79.7% (98/123)**

| Item | Value |
|---|---|
| **Server** | OPC UA IJT Server Simulator (`opc.tcp://localhost:40462`) |
| **Capability profile** | Full IJT Base Specification Coverage |
| **Run** | 2026-12-14 10:17 UTC · Duration 1m 9s |
| **Build** | commit `15c6e96` · run logs: https://github.com/umati/UA-for-Industrial-Joining-Technologies/actions/runs/49262877137 |

### 📊 Specification Test Overview

> 🚦 Review: 🔴 Failed · 🟠 Blocked · ⚪ Not Supported · ℹ️ With Notes

| Server Support Coverage | Validation Health | Specification Test Action Items | Server Scope Notes |
|:---:|:---:|:---:|:---:|
| **79.7%** | **49.0%** | **🔴 0 Failed · 🟠 0 Blocked** | **⚪ 6 Not Supported · ℹ️ 13 With Notes** |
| 98 / 123 CUs server-supported | 48 / 98 server-supported CUs validated | No action needed | Information only. Review scope and caveats |

**Live tests (unique):** 345 — 319 passed · 0 failed · 0 errors · 26 skipped · **CU-marked:** 858 · **CUs (123):** 48 exercised · 6 skipped only · 69 not run · 0 without tests

<details>
<summary><b>Per-CU test counts</b> — 123 CUs, 858 CU-marked tests, 889 CU test links</summary>

_A test linked to several CUs is counted in each CU row, so rows overlap and must not be summed. Exercised = at least one test passed, failed or errored; skips never count as exercised. Failed = test assertion failure; Error = setup/teardown failure._

| CU | Status | Tests | Passed | Failed | Error | Not Supported | Blocked | Accepted Policy | Environment | Skipped | Untested |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| IJT Abort Joining Process | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Acknowledge Results | Not run | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 7 |
| IJT Asset Connection Event | Exercised | 4 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| IJT Asset Connection State Event | Exercised | 4 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| IJT Asset Enable State Event | Exercised | 4 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| IJT Asset Management | Exercised | 38 | 18 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 20 |
| IJT Asset Management Accessory | Exercised | 5 | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Additional Information | Exercised | 8 | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Battery | Exercised | 11 | 11 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Battery Operation Cycle Counter | Exercised | 2 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Cable | Exercised | 6 | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Calibration | Exercised | 6 | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Controller | Exercised | 15 | 15 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Feeder | Exercised | 8 | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Health | Exercised | 6 | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Machinery Building Blocks | Exercised | 10 | 10 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Memory Device | Exercised | 4 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Monitoring Health | Exercised | 4 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Operation Counters | Exercised | 8 | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Power Supply | Exercised | 9 | 9 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Sensor | Exercised | 8 | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Service | Exercised | 4 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Servo | Exercised | 5 | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Software | Exercised | 4 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Sub Component | Exercised | 5 | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Tool | Exercised | 15 | 15 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Tool Operation Cycle Counter | Exercised | 2 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Asset Management Virtual Station | Exercised | 2 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Basic Result | Not run | 20 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 20 |
| IJT Batch Result | Exercised | 6 | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Batch Result Counters | Exercised | 4 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Consolidated Result With References | Exercised | 6 | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Decrement Joining Process Counter | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Delete Joining Process | Not run | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| IJT Delete Joint | Not run | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 7 |
| IJT Delete Joint Component | Not run | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 3 |
| IJT Delete Joint Design | Not run | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 3 |
| IJT Deselect Joining Process | Not run | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| IJT Disconnect Asset | Skipped only | 4 | 0 | 0 | 0 | 4 | 0 | 0 | 0 | 0 | 0 |
| IJT Enable Tool | Exercised | 6 | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Engineering Units | Exercised | 10 | 10 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Event Condition Classes | Exercised | 30 | 23 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 7 |
| IJT Event Payload | Exercised | 39 | 36 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 3 |
| IJT Event Payload Associated Entities | Exercised | 5 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 3 |
| IJT Event Payload Reported Values | Exercised | 5 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 3 |
| IJT Execute Operation | Skipped only | 4 | 0 | 0 | 0 | 4 | 0 | 0 | 0 | 0 | 0 |
| IJT Feedback Methods | Not run | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 6 |
| IJT Get Error Information | Skipped only | 4 | 0 | 0 | 0 | 4 | 0 | 0 | 0 | 0 | 0 |
| IJT Get Identifiers | Exercised | 9 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Get Joining Process | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Get Joining Process List | Not run | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 6 |
| IJT Get Joining Process Revision List | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Get Joint | Not run | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 8 |
| IJT Get Joint Component | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Get Joint Component List | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Get Joint Design | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Get Joint Design List | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Get Joint List | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Get Joint Revision List | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Get Latest Result | Not run | 13 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 13 |
| IJT Get Result By ID | Not run | 11 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 11 |
| IJT Get Result With Filter Criteria | Not run | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| IJT Get Selected Joining Program | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Identifiers Event | Exercised | 6 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Increment Joining Process Counter | Not run | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 8 |
| IJT Intervention Result | Exercised | 5 | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT IO Signals Methods | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Job Result | Exercised | 4 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Joining Process Management | Not run | 37 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 37 |
| IJT Joining Result Errors | Not run | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| IJT Joining Result Failure Reason | Not run | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| IJT Joining Result Overall Result Values | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Joining Result Step Results | Not run | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| IJT Joining Result Trace | Not run | 11 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 11 |
| IJT Joining System Base | Not run | 13 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 13 |
| IJT Joining System Identification | Not run | 14 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 14 |
| IJT Joining System Machinery Building Blocks | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Joint Component Data | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Joint Data | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Joint Design Data | Skipped only | 4 | 0 | 0 | 0 | 1 | 0 | 0 | 0 | 0 | 3 |
| IJT Joint Management | Not run | 25 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 25 |
| IJT Method Input Argument | Exercised | 13 | 8 | 0 | 0 | 0 | 0 | 5 | 0 | 0 | 0 |
| IJT Partial Consolidated Result | Exercised | 3 | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Reboot Asset | Skipped only | 4 | 0 | 0 | 0 | 4 | 0 | 0 | 0 | 0 | 0 |
| IJT Request Results | Not run | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 8 |
| IJT Request Unacknowledged Results | Not run | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 7 |
| IJT Requested Result Event Access | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Requested Result Variable Access | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Reset Identifiers | Exercised | 10 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 6 |
| IJT Reset Joining Process | Not run | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 3 |
| IJT Result Additional Data | Not run | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 8 |
| IJT Result Content | Exercised | 6 | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Result Event Access | Not run | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 8 |
| IJT Result Extended Meta Data | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Result External Identifiers | Not run | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 7 |
| IJT Result Internal Identifiers | Not run | 9 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 9 |
| IJT Result Management | Not run | 13 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 13 |
| IJT Result Processing Times | Not run | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 8 |
| IJT Result Processing Times Durations | Not run | 10 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 10 |
| IJT Result Value Final Tag | Exercised | 5 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| IJT Result Value Trace Point Index | Not run | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 7 |
| IJT Result Value Trace Point Time Offset | Not run | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 6 |
| IJT Result Variable Access | Not run | 9 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 9 |
| IJT Select Joining Process | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Select Joint | Not run | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 6 |
| IJT Select Process Event | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Self Contained Consolidated Result | Exercised | 8 | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Send Identifiers | Exercised | 14 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 10 |
| IJT Send Joining Process | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Send Joint | Not run | 8 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 8 |
| IJT Send Joint Component | Not run | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 6 |
| IJT Send Joint Design | Not run | 6 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 6 |
| IJT Set Calibration | Skipped only | 4 | 0 | 0 | 0 | 4 | 0 | 0 | 0 | 0 | 0 |
| IJT Set Joining Process Counter | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Set Joining Process Mapping | Not run | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 3 |
| IJT Set Joining Process Size | Not run | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 3 |
| IJT Set Offline Timer | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Set Time | Not run | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 4 |
| IJT Single Result | Not run | 5 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| IJT Start Joining Process | Not run | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| IJT Start Selected Joining | Not run | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 7 |
| IJT Sync Result | Exercised | 7 | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| IJT Sync Result Counters | Exercised | 4 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

**Skipped-only CUs (6)**

| CU | Tests | Main reasons |
|---|---:|---|
| IJT Disconnect Asset | 4 | Not Supported (4): Method 'DisconnectAsset' is not supported NOT SUPPORTED |
| IJT Execute Operation | 4 | Not Supported (4): Method 'ExecuteOperation' is not supported NOT SUPPORTED |
| IJT Get Error Information | 4 | Not Supported (4): Method 'GetErrorInformation' is not supported NOT SUPPORTED |
| IJT Joint Design Data | 4 | Not Supported (1): Conformance unit 'IJT Joint Design Data' is not supported NOT SUPPORTED |
| IJT Reboot Asset | 4 | Not Supported (4): Method 'RebootAsset' is not supported NOT SUPPORTED |
| IJT Set Calibration | 4 | Not Supported (4): Method 'SetCalibration' is not supported NOT SUPPORTED |

</details>

<a id="system-cus-needing-review"></a>

### 📋 CUs Needing Review — 19 rows

_Review rows only. Full 123-CU detail remains in `report.xlsx` and `report.html`._

| Status | CU | Server Supported | Reason | Tests | Passed | Not Supported | Blocked | Failures |
|---|---|---|---|---:|---:|---:|---:|---:|
| ⚪&nbsp;Not&nbsp;Supported | IJT Disconnect Asset | No | Method 'DisconnectAsset' is not supported | 4 | 0 | 4 | 0 | 0 |
| ⚪&nbsp;Not&nbsp;Supported | IJT Execute Operation | No | Method 'ExecuteOperation' is not supported | 4 | 0 | 4 | 0 | 0 |
| ⚪&nbsp;Not&nbsp;Supported | IJT Get Error Information | No | Method 'GetErrorInformation' is not supported | 4 | 0 | 4 | 0 | 0 |
| ⚪&nbsp;Not&nbsp;Supported | IJT Joint Design Data | No | Conformance unit 'IJT Joint Design Data' is not supported; Untested: No pytest report was emitted for this collected CU test. | 4 | 0 | 1 | 0 | 0 |
| ⚪&nbsp;Not&nbsp;Supported | IJT Reboot Asset | No | Method 'RebootAsset' is not supported | 4 | 0 | 4 | 0 | 0 |
| ⚪&nbsp;Not&nbsp;Supported | IJT Set Calibration | No | Method 'SetCalibration' is not supported | 4 | 0 | 4 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Asset Connection Event | Yes | Untested: No pytest report was emitted for this collected CU test. | 4 | 2 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Asset Connection State Event | Yes | Untested: No pytest report was emitted for this collected CU test. | 4 | 2 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Asset Enable State Event | Yes | Untested: No pytest report was emitted for this collected CU test. | 4 | 2 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Asset Management | Yes | Untested: No pytest report was emitted for this collected CU test. | 38 | 18 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Event Condition Classes | Yes | Untested: No pytest report was emitted for this collected CU test. | 30 | 23 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Event Payload | Yes | Untested: No pytest report was emitted for this collected CU test. | 39 | 36 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Event Payload Associated Entities | Yes | Untested: No pytest report was emitted for this collected CU test. | 5 | 2 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Event Payload Reported Values | Yes | Untested: No pytest report was emitted for this collected CU test. | 5 | 2 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Get Identifiers | Yes | Untested: No pytest report was emitted for this collected CU test. | 9 | 4 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Identifiers Event | Yes | Untested: No pytest report was emitted for this collected CU test. | 6 | 1 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Reset Identifiers | Yes | Untested: No pytest report was emitted for this collected CU test. | 10 | 4 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Result Value Final Tag | Yes | Untested: No pytest report was emitted for this collected CU test. | 5 | 4 | 0 | 0 | 0 |
| ℹ️&nbsp;With&nbsp;Notes | IJT Send Identifiers | Yes | Untested: No pytest report was emitted for this collected CU test. | 14 | 4 | 0 | 0 | 0 |

### 🧩 IJT Facet Support — 8 Supported · 9 Partial · 2 Not Supported

> 🚦 Support: ✅ Supported · ⚠️ Partially Supported · ⚪ Not Supported

_Auto-generated from the server profile and specification test outcomes. Full detail is in IJT Facet Breakdown._

- ⚪ **Joint Component** — Not Supported. Joint component send, list, read, data, and delete coverage.
- ⚪ **Joint Design** — Not Supported. Joint design send, list, read, data, and delete coverage.
- ⚠️ **Additional Asset Methods** — Partially Supported. Optional asset operation methods beyond the asset topology baseline.
- ⚠️ **Additional Process Methods** — Partially Supported. Optional joining process definition, mapping, counter, delete, and revision-list methods.
- ⚠️ **Asset Connection** — Partially Supported. Asset connection facet for DisconnectAsset and asset connection event coverage.
- ⚠️ **Asset Management Assets** — Partially Supported. Asset topology, asset identification, Machinery building blocks, health, service, calibration, and individual IJT asset type coverage.
- ⚠️ **Enable Tool** — Partially Supported. EnableAsset/enable-tool workflow support and corresponding asset enable state event coverage.
- ⚠️ **Event Management** — Partially Supported. Joining system event payload, condition classes, asset connection events, identifier events, process selection events, and event content fields.
- ⚠️ **Identifiers Methods** — Partially Supported. SendIdentifiers, GetIdentifiers, and ResetIdentifiers methods for attaching external entity identifiers to results.
- ⚠️ **Joint** — Partially Supported. Joint management base object and methods for sending, listing, selecting, reading, deleting, and revising joints.
- ⚠️ **Stored Result** — Partially Supported. Stored/requested result workflows including result requests, requested-result access, acknowledgements, and unacknowledged-result requests.
- ✅ **Basic Joining System** — Supported. Minimum conformance requirement for any OPC UA IJT server: JoiningSystem structure, identification, and Machinery building blocks.

_Showing the most relevant capability areas here. Full capability detail is in IJT Facet Breakdown. Capability area counts: 8 Supported · 9 Partially Supported · 2 Not Supported._

### 📐 IJT Facet Breakdown

<details>
<summary><b>21 facet rows</b></summary>

| Facet | Type | CUs | Server Supported CUs | Server Support % | Supported CUs Validated % | Outcome Counts | Outcome Rollup |
|---|---|---:|---:|---:|---:|---|---|
| IJT Result Server Facet | Facet | 12 | 12 | 100.0% | 0.0% | Not Applicable | ⚪&nbsp;No&nbsp;test&nbsp;result |
| IJT Joining Result Server Facet | Facet | 7 | 7 | 100.0% | 0.0% | Not Applicable | ⚪&nbsp;No&nbsp;test&nbsp;result |
| IJT Sync Result Server Facet | Facet | 2 | 2 | 100.0% | 100.0% | 🟢&nbsp;Supported: 2 | 🟢&nbsp;Supported |
| IJT Batch Result Server Facet | Facet | 3 | 3 | 100.0% | 100.0% | 🟢&nbsp;Supported: 3 | 🟢&nbsp;Supported |
| IJT Stored Result Server Facet | Facet | 5 | 3 | 60.0% | 0.0% | Not Applicable | ⚪&nbsp;No&nbsp;test&nbsp;result |
| IJT Asset Management Assets Server Facet | Facet | 23 | 23 | 100.0% | 100.0% | 🟢&nbsp;Supported: 22<br>ℹ️&nbsp;With&nbsp;Notes: 1 | 🟩&nbsp;Supported&nbsp;with&nbsp;Notes |
| IJT Identifiers Methods Server Facet | Facet | 3 | 3 | 100.0% | 100.0% | ℹ️&nbsp;With&nbsp;Notes: 3 | 🟩&nbsp;Supported&nbsp;with&nbsp;Notes |
| IJT Additional Asset Methods Server Facet | Facet | 9 | 2 | 22.2% | 0.0% | ⚪&nbsp;Not&nbsp;Supported: 5 | 🟩&nbsp;Supported&nbsp;with&nbsp;Notes |
| IJT Event Management Server Facet | Facet | 8 | 8 | 100.0% | 87.5% | ℹ️&nbsp;With&nbsp;Notes: 7 | 🟩&nbsp;Supported&nbsp;with&nbsp;Notes |
| IJT Enable Tool Server Facet | Facet | 2 | 2 | 100.0% | 100.0% | 🟢&nbsp;Supported: 1<br>ℹ️&nbsp;With&nbsp;Notes: 1 | 🟩&nbsp;Supported&nbsp;with&nbsp;Notes |
| IJT Asset Connection Server Facet | Facet | 3 | 2 | 66.7% | 100.0% | ℹ️&nbsp;With&nbsp;Notes: 2<br>⚪&nbsp;Not&nbsp;Supported: 1 | 🟩&nbsp;Supported&nbsp;with&nbsp;Notes |
| IJT Joining Process Base Server Facet | Facet | 2 | 2 | 100.0% | 0.0% | Not Applicable | ⚪&nbsp;No&nbsp;test&nbsp;result |
| IJT General Process Operations Server Facet | Facet | 6 | 6 | 100.0% | 0.0% | Not Applicable | ⚪&nbsp;No&nbsp;test&nbsp;result |
| IJT Sequential Process Operations Server Facet | Facet | 4 | 4 | 100.0% | 0.0% | Not Applicable | ⚪&nbsp;No&nbsp;test&nbsp;result |
| IJT Additional Process Methods Server Facet | Facet | 6 | 1 | 16.7% | 0.0% | Not Applicable | ⚪&nbsp;No&nbsp;test&nbsp;result |
| IJT Joint Server Facet | Facet | 8 | 7 | 87.5% | 0.0% | Not Applicable | ⚪&nbsp;No&nbsp;test&nbsp;result |
| IJT Joint Design Server Facet | Facet | 5 | 0 | 0.0% | Not Applicable | ⚪&nbsp;Not&nbsp;Supported: 1 | 🟩&nbsp;Supported&nbsp;with&nbsp;Notes |
| IJT Joint Component Server Facet | Facet | 5 | 0 | 0.0% | Not Applicable | Not Applicable | ⚪&nbsp;No&nbsp;test&nbsp;result |
| Basic Joining System Server Facet | Facet | 3 | 3 | 100.0% | 0.0% | Not Applicable | ⚪&nbsp;No&nbsp;test&nbsp;result |
| General Joining System Server Facet | Facet Group | 39 | 39 | 100.0% | 30.8% | 🟢&nbsp;Supported: 2<br>ℹ️&nbsp;With&nbsp;Notes: 10 | 🟩&nbsp;Supported&nbsp;with&nbsp;Notes |
| Joining System Selectable Features Server Facet | Facet Group | 84 | 59 | 70.2% | 61.0% | 🟢&nbsp;Supported: 33<br>ℹ️&nbsp;With&nbsp;Notes: 3<br>⚪&nbsp;Not&nbsp;Supported: 6 | 🟩&nbsp;Supported&nbsp;with&nbsp;Notes |

</details>

<details>
<summary><b>Test Client Environment</b></summary>

| Item | Value |
|---|---|
| Test Client commit | `15c6e96` |
| Python | 3.14.10 |
| asyncua | 2.1.0 |
| Host OS | Windows-2025Server-10.0.26100-SP0 |
| Repro command | `python run_all_tests.py` |
| Run logs | https://github.com/umati/UA-for-Industrial-Joining-Technologies/actions/runs/49262877137 |

</details>

<details>
<summary><b>Skip &amp; Expected-Failure Diagnostics</b></summary>

_Diagnostic skip buckets and expected failures. The "Not Supported:" reasons are intentionally filtered here — server-unsupported CUs are tracked separately in "CUs Needing Review"._

##### Diagnostic Skips

| Reason | Count |
|--------|------:|
| COMPANION SPEC PROFILE NOTE - Optional AssetManagement method 'DisconnectAsset' is absent; dedicated method CU tracks server support | 1 |
| COMPANION SPEC PROFILE NOTE - Optional AssetManagement method 'ExecuteOperation' is absent; dedicated method CU tracks server support | 1 |
| COMPANION SPEC PROFILE NOTE - Optional AssetManagement method 'GetErrorInformation' is absent; dedicated method CU tracks server support | 1 |
| COMPANION SPEC PROFILE NOTE - Optional AssetManagement method 'RebootAsset' is absent; dedicated method CU tracks server support | 1 |
| COMPANION SPEC PROFILE NOTE - Optional AssetManagement method 'SetCalibration' is absent; dedicated method CU tracks server support | 1 |

</details>

---
### 📎 Report References

- Term reference: see [REPORT_GLOSSARY.md](https://github.com/umati/UA-for-Industrial-Joining-Technologies/blob/15c6e9612f812e3ee51a3aaecd241e0cf5b5cf0d/OPC_UA_Clients/Release2/IJT_Test_Client/docs/REPORT_GLOSSARY.md) for definitions of report terms.
- Full detail: download `report.xlsx` or `report.html` from the run artifacts.

---

<a id="system-component-test-results"></a>

### 🧬 Component Test Results — 5 components

| 🚦 | Component | Validation Scope | Container Test Results | Live/System Test Results | Notes |
|:--:|:----------|:-----------------|:-------------------|:---------------------|:------|
| ✅ | OPC UA Server | Linux container plus Windows live server processes | &bull; ✅&nbsp;Passed: 10<br>&bull; ⏭️&nbsp;Skipped: 0 | Dedicated Windows ports 40461/40462/40464 feed client live suites | Docker smoke proves packaged Linux startup and namespace reachability |
| ✅ | Web Client | Docker unit/prod checks plus live Python/WebSocket and browser E2E | &bull; Python<br>&nbsp;&nbsp;&bull; Not Reported<br>&bull; JavaScript<br>&nbsp;&nbsp;&bull; Not Reported | &bull; Python/WebSocket Live<br>&nbsp;&nbsp;&bull; ✅&nbsp;Passed: 39<br>&nbsp;&nbsp;&bull; ⏭️&nbsp;Skipped: 0<br>&bull; Browser E2E<br>&nbsp;&nbsp;&bull; Not Reported | Headless Chromium baked into the IJT Browser CI image |
| ⏭️ | Test Client | Live specification test harness against OPC UA server | ➖ Not Applicable | &bull; Smoke<br>&nbsp;&nbsp;&bull; ✅&nbsp;Passed: 10<br>&nbsp;&nbsp;&bull; ⏭️&nbsp;Skipped: 0<br>&bull; Specification Tests<br>&nbsp;&nbsp;&bull; ✅&nbsp;Passed: 318<br>&nbsp;&nbsp;&bull; ⏭️&nbsp;Skipped: 26 | Capability and diagnostic notes grouped below |
| ✅ | Console Client | Live Python client behavior and OPC UA security coverage against OPC UA server | &bull; Not Reported | &bull; ✅&nbsp;Passed: 18<br>&bull; ⏭️&nbsp;Skipped: 0 | No additional notes |
| ✅ | C# Client | Nightly xUnit live behavior and OPC UA security coverage against OPC UA server | &bull; Not Reported | &bull; ✅&nbsp;Passed: 0<br>&bull; ⏭️&nbsp;Skipped: 0 | Nightly baseline check |

---

<a id="system-specification-test-suites"></a>

### 📑 Specification Test Suites — 2 suites

| Suite | Port | Live Tests | Skipped | Notes |
|:------|-----:|----------:|--------:|:------|
| Test Client — Smoke sanity | 40462 | 10 ✅ | 0 | Server and namespace reachability |
| Test Client — Specification Tests | 40462 | 318 ✅ | 26 ⏭️ | Capability and diagnostic notes grouped below ([Skip Details](#system-skip-details)) |

---

<a id="system-skip-details"></a>

### ⏭️ Skip Details

_Each suite below is collapsed by default — click to inspect skip reasons._

Server capability gaps are listed in [CUs Needing Review](#system-cus-needing-review) above (21 skips folded out of diagnostics).

---

### 🧭 Companion Spec Profile Notes

_These notes cover companion-spec profile areas that are intentionally outside the active server profile._

<details><summary><b>Companion Spec Profile Notes</b> — 5 skips</summary>

| Reason | Count |
|:-------|------:|
| COMPANION SPEC PROFILE NOTE - Optional AssetManagement method 'DisconnectAsset' is absent; dedicated method CU tracks server support | 1 |
| COMPANION SPEC PROFILE NOTE - Optional AssetManagement method 'ExecuteOperation' is absent; dedicated method CU tracks server support | 1 |
| COMPANION SPEC PROFILE NOTE - Optional AssetManagement method 'GetErrorInformation' is absent; dedicated method CU tracks server support | 1 |
| COMPANION SPEC PROFILE NOTE - Optional AssetManagement method 'RebootAsset' is absent; dedicated method CU tracks server support | 1 |
| COMPANION SPEC PROFILE NOTE - Optional AssetManagement method 'SetCalibration' is absent; dedicated method CU tracks server support | 1 |

</details>

---

<a id="system-performance-benchmarks"></a>

### ⏱️ Performance Benchmarks — 2 benchmarks

| Benchmark | Samples | min (ms) | average (ms) | max (ms) | Target | Result |
|:----------|--------:|---------:|-------------:|---------:|:-------|:------:|
| Console Client — Result Transfer Time | 20 | 64.08 | 87.08 | 104.88 | Average &lt; 500 ms · 90% of samples &lt; 500 ms | ✅ Pass |
| IJT Performance Client — Result Latency Benchmark | 20 | 19.60 | 62.90 | 110.97 | Average &lt; 500 ms · 90% of samples &lt; 500 ms | ✅ Pass |

_TOTAL = end of joining operation → client callback. The visible table shows min, average, and max latency. The Pass/Fail gate also requires at least 90% of samples to stay below the target. Per-sample timing pipeline details are recorded in JUnit XML test artifacts._

---

<a id="system-performance-hotspots"></a>

### ⏱️ Performance Hotspots

<details><summary><b>Click to expand</b> — job, browser, C# and Test Client timing drilldown</summary>

> Source order: current workflow run jobs API first, then Web Client timing JSON, C# TRX artifacts, and Test Client JUnit durations when available. Missing timing data is omitted rather than estimated.

| Source | Item | Duration | Status |
|:-------|:-----|---------:|:-------|
| Workflow job | 🏁 Test Client - Windows Live (port 40462) | 2.4 min | Cancelled ⚪ |
| Workflow job | Web Client - WebSocket Connection | 2.3 min | Cancelled ⚪ |
| Workflow job | Web Client - Direct OPC UA | 2.2 min | Cancelled ⚪ |
| Workflow job | C# Client - Live Tests (port 40464) | 2.0 min | Cancelled ⚪ |
| Workflow job | Console Client - Windows Live Tests (port 40461) | 2.0 min | Passed ✅ |
| Workflow job | Performance Client - Windows Live Benchmark (port 40485) | 1.4 min | Passed ✅ |
| Workflow job | Web Client - WebSocket API | 1.2 min | Cancelled ⚪ |
| Workflow job | Web Client - Docker Tests | 1.0 min | Cancelled ⚪ |
| Workflow job | Browser CI image - resolve digest | 41.0 s | Passed ✅ |
| Workflow job | OPC UA Server - Docker Smoke | 36.0 s | Passed ✅ |

#### Bottleneck Spotlight

> 🏁 **Test Client - Windows Live (port 40462)** is the current longest reliable timing source (2.4 min, Workflow job).

<details><summary><b>Test Client Specification Test Timing Details</b></summary>

| Test | Duration | Outcome |
|:-----|---------:|:--------|
| test_send_identifier_methods_present_in_method_set[SendIdentifiers] | 5.3 s | Success |
| test_all_simulated_event_use_cases_raise_joining_system_events[asset_state-event_types0] | 5.0 s | Success |
| test_sync_result_has_sync_classification | 4.4 s | Success |
| test_result_values_engineering_units_use_eu_information_type | 4.2 s | Success |
| test_joining_system_event_type_is_subscribable | 4.2 s | Success |
| test_reset_identifiers_callable | 2.1 s | Success |
| test_enable_asset_callable_with_tool_product_instance_uri | 2.1 s | Success |
| test_get_identifiers_callable | 2.1 s | Success |
| test_controller_serial_number_write_rejected | 2.1 s | Success |
| test_all_simulated_event_use_cases_raise_joining_system_conditions[configuration_system_user_maintenance-event_types7] | 1.8 s | Success |

</details>

</details>


---

<a id="system-warnings-baseline"></a>

### ⚠️ Warnings and Baseline Checks

<details><summary><b>Click to expand</b> — skip policy, baseline, and artifact warnings</summary>

#### Report Warnings

⚠️ **Test Client — Specification Tests**: 344 tests (-699 vs minimum 1,043) — tests may have disappeared. Investigate and re-anchor with `python tests/tools/update_integration_baseline.py --run 49262877137 --suite tc_tests`.
⚠️ **Web Client — Python/WebSocket Live**: 39 tests (-88 vs minimum 127) — tests may have disappeared. Investigate and re-anchor with `python tests/tools/update_integration_baseline.py --run 49262877137 --suite wc_live`.
⚠️ **C# Client — Live**: 0 tests (-110 vs minimum 110) — tests may have disappeared. Investigate and re-anchor with `python tests/tools/update_integration_baseline.py --run 49262877137 --suite cs_live`.


</details>


---

<a id="system-artifacts-and-drilldown"></a>

### 📎 Artifacts and Drilldown

<details><summary><b>Click to expand</b> — where to find raw JUnit, drill-down, and security results</summary>

> 📦 **Artifacts** — JUnit XML &nbsp;·&nbsp; 📋 **Checks** tab — per-test drill-down
> 🔒 Security audit (zizmor) results are in **CI** → Security → Code Scanning

<details><summary><b>Browser CI Image</b></summary>

| Field | Value |
|:------|:------|
| Plan | `cached` |
| Image ref | `ghcr.io/umati/ua-for-industrial-joining-technologies/ijt-browser-ci@sha256:d02a3eb9ba1166a932645b163f34944007c63312dc4e518d991cc44af5ef60f6` |
| Inputs fingerprint | `e4f533e3d99cc30eb6b21edc57f5fb4e19875e1de21065b5e4905a2bc1ae5366` |

</details>

</details>

---

<a id="system-per-client-quick-index"></a>

### 📚 Per-Client Quick Index — 5 clients

| Client / Component | Appears In |
|:-------------------|:-----------|
| OPC UA Server | [Test Results](#system-test-results) · [Component Test Results](#system-component-test-results) · [Performance Hotspots](#system-performance-hotspots) |
| Web Client | [Test Results](#system-test-results) · [Component Test Results](#system-component-test-results) · [Performance Hotspots](#system-performance-hotspots) |
| Test Client | [Test Results](#system-test-results) · [Component Test Results](#system-component-test-results) · [Specification Test Suites](#system-specification-test-suites) · [Specification Test Report](#system-test-client-specification-test-report) · [Performance Hotspots](#system-performance-hotspots) |
| Console Client | [Test Results](#system-test-results) · [Component Test Results](#system-component-test-results) · [Performance Benchmarks](#system-performance-benchmarks) |
| C# Client | [Test Results](#system-test-results) · [Component Test Results](#system-component-test-results) · [Performance Hotspots](#system-performance-hotspots) |

---
Reports (no sign-in): [Runs](https://umati.github.io/UA-for-Industrial-Joining-Technologies/) · [CI](https://umati.github.io/UA-for-Industrial-Joining-Technologies/latest/ci/) · [System Tests](https://umati.github.io/UA-for-Industrial-Joining-Technologies/runs/49262877137/)
