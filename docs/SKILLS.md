# UA-for-Industrial-Joining-Technologies — Developer Reference

> For project-specific detail, read the SKILLS.md in each sub-project.
> For user setup, read the client README. For pip deployment and source reuse,
> read the [Python Client Integration Guide](PYTHON_CLIENT_INTEGRATION.md).

---

## Repo Identity

| Item | Value |
|------|-------|
| **Repo** | `UA-for-Industrial-Joining-Technologies` |
| **Purpose** | VDMA OPC UA Industrial Joining Technologies (IJT) reference implementations |
| **OPC UA Spec** | OPC 40450-1 (Joining Base), OPC 40451-1 (Tightening) |
| **Working group** | VDMA OPC UA IJT Working Group |

---

## Developer Setup & Hygiene

### Pre-Commit Hooks — Auto-Fix on Every Commit

This repo uses [pre-commit](https://pre-commit.com/) to automatically fix formatting and line-ending issues **before any commit is recorded**. Most hooks are auto-fixers — they silently reformat files so the commit succeeds on the second attempt.

> **Detector hooks that block by design**: `check-json`, `check-yaml`, `check-toml` (config syntax errors), `check-merge-conflict` (stray `<<<<<<<`), `debug-statements` (stray `breakpoint()`). These require manual fixes before committing.

**First-time setup** (once per clone): the root launcher prepares its own Python
tooling environment. There is no global pip installation.
```powershell
python .\run_precommit_all.py
.\.state\tools\precommit-py314\Scripts\python.exe -m pre_commit install
```
The example uses Python 3.14; the directory suffix follows the Python major/minor
version. On POSIX use `.state/tools/precommit-py314/bin/python` instead.
The three Python runners (Console, Web, Test) call `pre-commit install` automatically on first local, non-CI run. For CSharp, Node, and Server runners — or direct git use — run it manually once after cloning.
For the simplest all-in-one pre-commit check before committing, run `python run_precommit_all.py` from the IJT repo root. It runs the root hooks and Envelope hooks (when present), then runs dependency vulnerability gates: `npm audit --omit=dev --package-lock-only --audit-level=high` for Node Client, Web Client, and Envelope lockfiles, `pip-audit` across IJT + Envelope Python requirement files and every Python client `uv.lock`, plus NuGet vulnerability audit for the C# Client (`dotnet list package --vulnerable --include-transitive`).
`run_precommit_all.py` and the Node/Web Client `run_all_tests.py` runners enforce npm audit in **strict mode by default** (`IJT_NPM_AUDIT_MODE=strict`): registry timeout/connectivity errors fail the run, because vulnerability status is unknown. Their npm audit calls use a 15-second process limit plus bounded npm fetch settings, preventing an advisory-service outage from hanging a suite for 5–10 minutes. For explicitly offline local runs, set `IJT_NPM_AUDIT_MODE=offline` to allow continuing only on recognized npm registry connectivity failures. GitHub application/static lanes use the same availability policy so an external advisory-service outage is reported as infrastructure rather than a product defect; real high/critical findings and non-network tool errors still fail. The dependency-security workflow reviews pull-request dependency changes, monitors all ecosystems daily in offline mode, and provides manual strict release qualification. **Renovate security lane:** `osvVulnerabilityAlerts` plus GitHub `vulnerabilityAlerts` open dedicated lowest-fix security PRs (labels `security`/`dependencies`, manual merge, no age/schedule gate) so newly published advisories are remediated without blocking unrelated dependency bumps. Keep Dependabot alerts enabled. See `docs/DEVELOPMENT.md` (Renovate security remediation lane).

**Known unpatched dev advisory (`braces`, Envelope only):** GHSA-vfj7-8cjw-p6xm has no
patched `braces` release. The public Web Client lockfile no longer carries it: stylelint 18
replaced `micromatch` with `tinyglobby`. The private Envelope checkout still has the
devDependency chain (stylelint 17 → micromatch → braces) until that lockfile takes the same
coupled stylelint 18 + stylelint-config-standard 41 bump. Production `npm audit --omit=dev`
stays clean by design; do not force-pin a fake fixed version. Maintainer detail:
Envelope [`SECURITY.md`](../OPC_UA_Clients/Release2/IJT_Web_Client/src/javascripts/views/envelope/SECURITY.md).

---

### Graceful Handling of Missing Optional Tools

Project test runners use `scripts/dependency_helpers.py` to handle missing optional
tools. The comprehensive `run_precommit_all.py` gate has a different contract:
required package tooling and public-project inputs must be available, or it fails.
It prepares pip-audit before starting workers and never installs it inside a worker.
Envelope remains optional: an absent or uninitialized private checkout is ignored.

**Root-locked CLIs (not optional installs):** `zizmor` syncs from root `uv.lock`
into `.venv`. Provision failure, High/Critical findings, and tool/parse errors
all **FAIL** (hard gate). Root `.venv` is runner-owned — do not install ad-hoc
packages there. Authoritative procedure:
[DEVELOPMENT.md](DEVELOPMENT.md#what-is-handled-automatically)
([Adding a root-locked CLI](DEVELOPMENT.md#adding-a-root-locked-cli)).

**Behavior:**
- Missing Docker (or Windows-container mode)? → Docker-dependent suites report `SKIP` (with the underlying daemon error or timeout diagnostic retained), and the root runner still runs remaining suites before exiting `1` because required suites did not execute.
- Missing .NET SDK? → C# suites report `SKIP` while Python/Node suites continue, and the root runner exits `1` for incomplete full-suite validation.
- Missing npm? → npm-dependent stages report `SKIP`, and targeted or CI runs exit `1` rather than reporting `PASS`.
- Missing OS/binary scanners (trivy, actionlint, …)? → Optional local pre-flight checks report `SKIP` without failing a full root run (CI remains authoritative). `hadolint` is auto-downloaded (pinned, SHA-256) by `scripts/ensure_hadolint.py` and never soft-skipped on hosted CI hosts (containers soft-skip, image packaging is gated separately).
- Missing Python packages for a client/root lockfile? → Auto-sync via `uv` on first run (no manual pip).

The root runner uses a 4-state result contract (`PASS`, `FAIL`, `SKIP`, `INCOMPLETE`) and exits `0` only when every required suite executes and passes (legitimate optional test skips inside passing suites and optional local GHA pre-flight skips are permitted). Any failed, incomplete, or skipped required suite causes exit code `1` and never prints `ALL TESTS PASSED`. An explicitly requested root `--suite` exits `1` unless its status is `PASS`. Standalone `IJT_Web_Client/run_all_tests.py` likewise exits `1` on failed, skipped, or incomplete required execution, verifies JUnit XML counts on pytest, Vitest, Playwright, and Docker unit stages, and exchanges a per-invocation `IJT_CHILD_RESULT_FILE` + `IJT_CHILD_RUN_TOKEN` contract with the root runner.
The root audit gate reports missing
.NET/npm system prerequisites as incomplete validation by default, while `--strict`
requires them. Package preparation failures remain blocking. The explicitly selected
npm offline policy remains as documented above.

Check each runner's documented result contract rather than treating a skip or zero exit code without verifiable results as evidence that checks ran.

**For CI**, environment variables enable strict mode:
- `IJT_CSHARP_STRICT_DOTNET_PREREQS=1` → Fail if .NET SDK missing (used by GitHub Actions)
- Envelope private-module checks default to `auto` (skip when submodule absent), can be forced with `require` flag.

**What happens on `git commit`:**
1. `ruff-format` rewrites Python files with wrong indentation/quotes/blank-lines
2. `ruff --fix` applies safe lint fixes
3. `end-of-file-fixer` and `mixed-line-ending` normalise LF/CRLF
4. `trailing-whitespace` strips trailing spaces
5. `eslint-node-client` lints Node Client JS (`.js`, `.mjs`)
6. `css-node-client` runs the Node Client CSS checker
7. `eslint-web-client` lints Web Client JS (`src/javascripts/`, `config.js`)
8. `stylelint-web-client` lints Web Client CSS (`src/resources/css/`)
9. `workflow-policy-guard` runs the root workflow/baseline policy tests when workflow YAML, `tests/test_root_runner.py`, or the Integration test-count baseline changes
10. `check-github-workflows` validates workflow files against the GitHub Actions schema
11. `zizmor` audits workflow security at the same High/Critical severity policy used by the root runner

JS hooks (#5–#8) run with the project's own `node_modules` via `npm --prefix` — no global
install required. They only trigger when matching files are staged.
The CI `pre-commit` job runs the same hook set on all files and skips only the
npm-backed JS hooks, because the dedicated Node and Web JavaScript CI jobs own
their full `npm ci` setup and lint/audit gates.

Multi-exception style rule: always write `except (A, B):`, never `except A, B:`. This is enforced
by the unit-level guard test (`test_ruff_format_guard.py`) which verifies ruff does not corrupt
parenthesized except clauses — see **Key Technical Decisions** below.

If a hook modifies files, the commit is aborted. Review the fixes, stage the
intended changes again, then retry the commit; modified files are not automatically
restaged.

**Auto-generated files excluded**: `OPC_UA_Clients/Release2/IJT_CSharp_Client/Types/` is excluded from all hooks (set in `.pre-commit-config.yaml` and root `pyproject.toml`). Never edit those files manually.

---

### Virtual Environment Naming Convention

Each Python project uses separate environments for runtime, tests, and containerized runs:

| Directory | Created by | Contents | Typical use |
|-----------|-----------|----------|-------------|
| **Repo root** `.venv` | Root `run_all_tests.py` (`uv sync --locked --group dev`) | Root-locked CLIs from root `uv.lock` (e.g. `zizmor`) | Root runner GHA preflight; future root Python tooling |
| Client `.venv` | `setup_client.py` / `setup_project.py` / Performance `run_fleet.py` | Runtime dependencies (`uv sync --locked --no-dev`) | Application runtime using the environment's Python |
| Client `.venv_test` | Client `run_all_tests.py` (all Release2 Python clients, including Performance) | Runtime + dev dependencies (`uv sync --locked`) | Normal local test runs |
| Client `.venv_ci` | Client `run_all_tests.py --ci-mode` (local only) | Runtime + dev dependencies (`uv sync --locked`) | Local CI-mode mirror without using system Python |
| `/opt/ijt_venv` | Web Docker image build; setup reuses it | Locked runtime dependencies | Docker container runtime |

> **WSL**: `bootstrap_wsl.sh` calls `setup_project.py` after OS provisioning — uses client `.venv` like every other host.

Use client `.venv` for running the application, `.venv_test` for normal local tests, and `.venv_ci` for local `--ci-mode` runs. Do not mix them. Root `.venv` is only the monorepo-root toolchain (not a client runtime).

Each Python **client** installs from its own `uv.lock`. The **repository root** is also a uv project (`pyproject.toml` + `uv.lock`) for root-runner CLIs — it is **not** a uv workspace that joins clients. Never edit a lock by hand; update the owning `pyproject.toml` and run `uv lock` in that directory (root or client). Client test runners target `.venv_test` / `.venv_ci`; plain client `uv sync` targets `.venv`. The reviewed uv CLI pin is repo-root `.uv-version`; local launchers install that version from PyPI into `.state/tools/` when needed (no global Python changes). GitHub Actions use `$/.github/actions/setup-uv-pypi` (same pin, same PyPI channel). CI/Docker must already have that pin available — bootstrap downloads are disabled when `GITHUB_ACTIONS` or `IS_DOCKER` is set. Canonical package workflow: [Development — Python Packages](DEVELOPMENT.md#python-packages).

Root audit tasks have a global two-worker limit. npm projects run sequentially
within one task, continuing after failures. All four client locks include runtime
and development groups in their frozen audit exports. Exact pins use pip-audit's
no-resolution path; unsupported flags produce an explicit full-resolution
fallback. Remaining requirements still use resolution. Task output is buffered
and results are printed in stable order with timings; required failures aggregate
to a nonzero exit.

The local root orchestrator uses `.state/tools/root-tests-py<major><minor>/`
for root pytest/smoke packages (separate from root `.venv` / zizmor). Root
pre-commit uses `precommit-py<major><minor>/`. CI/Docker use their supplied interpreter.

Both `setup_*.py` and `run_all_tests.py` remove stale legacy directories (`venv/`, `venv_test/`, `env/`, `ENV/`, `.venv_backup/`) on startup. A fresh clone always starts clean automatically.

---

### Running Tests — Project Isolation

Run tests from each project's own directory, not from the repo root.

```sh
# ✅ Correct — run from project directory
cd OPC_UA_Clients/Release2/IJT_Web_Client && pytest tests/python/unit/
cd OPC_UA_Clients/Release2/IJT_Console_Client && pytest tests/unit

# ❌ Wrong — from repo root, both conftest.py files collide
pytest OPC_UA_Clients/Release2/IJT_Web_Client/tests OPC_UA_Clients/Release2/IJT_Console_Client/tests
```

Running multiple Python clients together in a single root `pytest` invocation causes `ImportPathMismatchError` because both trees have `tests/conftest.py`. The CI workflows and `run_all_tests.py` both enforce per-project `working-directory`.

**Repo-root infrastructure tests** live under `tests/` (root-tests interpreter under
`.state/tools/`) — separate from client suites and from root `.venv` (locked CLIs
such as zizmor). They run automatically in both `run_all_tests.py` (`repo-static-root-tests`
under Repo Checks) and the CI `pre-commit` job with strict JUnit verification. See
[DEVELOPMENT.md](DEVELOPMENT.md).

**For local full-suite runs**: Use each project's `run_all_tests.py` from its own directory, or the repo root orchestrator which delegates each runner with the correct `cwd` and syncs root `.venv` for zizmor before Phase 1a.
The root orchestrator forces Python child runners to UTF-8 output so nested
runner banners, skip reasons, and advisory tool messages render consistently on
Windows terminals and captured logs.
Use `python run_all_tests.py --ci-mode` when a local run must exercise the same
CI codepaths as GitHub Actions; the flag sets `CI=1` before child runners start.
Local `--ci-mode` Python suites use `.venv_ci`; only `GITHUB_ACTIONS=true` or
`IS_DOCKER=true` may use the provided `sys.executable` directly.

---

### Pytest Temp Root Policy

All three Python clients use a **project-local** `tmp/pytest/` directory as the pytest basetemp so that temp files
are always created under the repo tree and gitignored automatically.  Set `IJT_USE_SYSTEM_BASETEMP=1` to override
and use the OS default temp location instead.

| Project | Basetemp configuration |
|---------|------------------------|
| `IJT_Console_Client` | `pytest_configure` hook in `conftest.py` (CWD-independent absolute path) |
| `IJT_Test_Client` | `pytest_configure` hook in `conftest.py` |
| `IJT_Web_Client` | `pytest_configure` hook in `tests/conftest.py` |

`tmp/` is gitignored in each project. `tmp_path_retention_policy = "failed"` retains artifacts only for failing tests.

---

### Automatic Cleanup — post-run

Every `run_all_tests.py` calls `_cleanup_caches()` after writing reports. Cleanup is **self-contained** — each runner only cleans its own directory tree.

| Runner | Scope | Removes |
|--------|-------|---------|
| Sub-project runners | Own project dir (recursive) | `__pycache__`, `.ruff_cache`, `.mypy_cache`, `.coverage*`, `*.pyc` |
| Root orchestrator | Repo root only (non-recursive) | Same + `pki/`, `PKI/` |

`.pytest_cache` is cleaned post-run (regenerates on next run; `--lf`/`--ff` only work within the same session). Always preserved: `test-results/` (reports). The root orchestrator may create `tmp/runner-env/` for delegated tool caches; it is runtime state and must remain untracked.

**Prevention (before cleanup):** every `run_all_tests.py`, `setup_*.py`, and `conftest.py` sets `PYTHONDONTWRITEBYTECODE=1` + `sys.dont_write_bytecode = True` before local imports, so `__pycache__` is never written by the runner or its child processes (root ruff allows the resulting `E402` for `**/run_all_tests.py`, `scripts/**`, and `**/setup_*.py`). Tool caches are redirected under `tmp/` (`[tool.mypy] cache_dir = "tmp/mypy-cache"`, ruff `cache-dir = "tmp/ruff-cache"`). Direct `pytest tests` from the repo root uses `tests/conftest.py`, whose `pytest_sessionfinish` hook removes `tmp/ruff-cache`, `tmp/mypy-cache`, `tmp/pytest`, `tmp/pytest_tmp`, and `tmp/pytest-root-tests` (set `IJT_PRESERVE_TEST_ARTIFACTS=1` to keep them for debugging).

---

### pyfakefs — Filesystem-Touching Unit Tests

`IJT_Console_Client` and `IJT_Web_Client` use **`pyfakefs`** for all unit tests that simulate virtual environment layouts. The `fs` fixture intercepts `pathlib`, `os`, `shutil`, and `zipfile` calls in-process — no real files are written for those tests, eliminating OS ACL issues on Windows (writing `.venv/Scripts/python.exe` can trigger security policies that lock containing directories).

```python
# After — all filesystem ops are in-memory, no real disk writes
def test_finds_direct_exe(self, fs, monkeypatch):
    exe = Path("/fake/sim") / sc.SIMULATOR_EXE_NAME
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"fake exe")
```

`pyfakefs~=6.1` is in `[dependency-groups] dev` for both Console and Web clients. Works identically on Windows, Linux, and macOS.

The `tests/fixtures/` directory is created at runtime by `conftest.py` (`pytest_configure`) — no `.gitkeep` needed.

---

### Coverage Configuration

Coverage is configured in each project's `pyproject.toml`. **Never hardcode thresholds in runner scripts** — config files are the version-controlled source of truth.

| Project | `fail_under` | Notes |
|---------|-------------|-------|
| Web Client | **95%** | Configured in `pyproject.toml` — applies to Python unit run. |
| Console Client | **95%** | Configured in `pyproject.toml` — applies to unit run |
| Test Client | **95%** | Configured in `pyproject.toml` — live-test-only helpers reduce coverage on conformance-only runs; `tests/unit/` supplements with pure-logic coverage |

Python coverage gates measure runtime application/helper code and intentionally omit tests, virtual environments, local setup scripts, runner scaffolding, and live-only tests.

**C# Client (coverlet)**: Exclusions defined in `coverlet.runsettings` — excludes `UAModel` (auto-generated OPC UA type bindings) and `Program` namespaces, plus `[GeneratedCode]`, `[ExcludeFromCodeCoverage]`, and `[CompilerGeneratedAttribute]` attributes. CI passes `--settings coverlet.runsettings` to `dotnet test` so exclusions are applied to both collection and the summary table.
The C# runner treats 95% as the advisory line-coverage floor for the non-generated client code it parses from Cobertura output.

**Node Client (JavaScript/Vitest)**: Coverage threshold is NOT in pyproject.toml (JS project).
- Hard gate: `coverage.thresholds.lines = 95` in `vitest.config.mjs`
- Ratchet floor: `_COVERAGE_THRESHOLD = 95.0` in `IJT_Node_Client/run_all_tests.py` — WARN-only, advisory/non-gated. Aspirational goal: 100%.
- Coverage reporters: `text-summary`, `cobertura` — the cobertura XML is parsed by the CI report job

**Web Client JS (Vitest)**: Threshold enforced at 95% via `vitest.config.mjs` `thresholds.lines`. Reporters: `text`, `lcov`, `cobertura`. Config also sets a **15s** `testTimeout` / `hookTimeout` and caps `maxWorkers` (standalone: half cores, max 8; under root Phase 1a: `IJT_VITEST_MAX_WORKERS`, default `cpu_count//4` max 8) so nested parallel static suites do not spawn one worker per file on loaded hosts. Node Client Vitest uses the same worker/timeout policy.

#### Coverage maintenance policy

The documented thresholds above are stable regression buffers and must not be
raised merely because a point-in-time run exceeds them. CI artifacts and local
runner output are the source of truth for current percentages; do not maintain
volatile measured values in contributor documentation. Improve execution through
behavior-valid tests and retain any platform-dependent paths in measurement
rather than adding exclusions to improve reported coverage.

---

### Runner Step Result Model — PASS / WARN / FAIL / SKIP

All Python runner scripts (`run_all_tests.py`) use a `_StepResult` class with four distinct states. **Do not collapse WARN into PASS or FAIL** — the distinction is enforced by unit tests.

| Field | State | Colour | Counts as | Use for |
|-------|-------|--------|-----------|---------|
| `ok=True, warn=False` | **PASS** | green | `passed` | Tool ran clean |
| `warn=True` | **WARN** | yellow | `warned` (never `failed`) | Advisory tool: ran but output unreadable, or found non-critical issues |
| `ok=False, warn=False` | **FAIL** | red | `failed` → suite FAIL | Real defect or gate violation |
| `skipped=True` | **SKIP** | yellow | `skipped` | Tool not installed / Not Applicable |

**Exception — root-locked CLIs (zizmor):** After `uv sync --locked`, empty or
unparseable output is **FAIL**, not SKIP/WARN. Missing install is also **FAIL**
(provisioned from `uv.lock`, never an optional host tool). See
[DEVELOPMENT.md](DEVELOPMENT.md#what-is-handled-automatically).

**Advisory tool rule**: Tools whose failures are inherently non-actionable on the local/CI environment (Semgrep SSL, pyright advisory, pip-audit network) must use `result.warn = True` or `skipped=True` — **never** `result.ok = False`. Setting `ok=False` converts an advisory observation into a suite-blocking failure. Actionable dependency findings are different: `pip-audit` findings with fix versions must fail the owning Python check; advisory-only findings may pass with an explicit note. Root-locked zizmor is **not** advisory.

**Semgrep preflight rule**: When a runner uses `--config=p/default`, the network preflight must probe `https://semgrep.dev/c/p/default`, not only `https://semgrep.dev/`. Use `requests` when available so the preflight follows the same certifi/TLS trust path as Semgrep and pip-audit. Keep `requests` optional inside the helper and annotate that import with `# type: ignore[import-untyped]` unless `types-requests` is a required dev dependency. Optional imports used by runner/report tooling are covered by the root optional-import typing guard, including untyped imports and forward-annotation/reimport patterns that mypy flags as `no-redef`. The root host can be reachable while the rule download path fails TLS/auth, which otherwise costs roughly 100 seconds and emits traceback noise before producing the same advisory WARN.

**pip-audit preflight rule**: pip-audit must preflight `https://pypi.org/pypi/pip/json`, not the PyPI root page, and must use `--progress-spinner off`, `--timeout 5`, and a project-local `--cache-dir`. Local parent-process timeout should be short (30s); CI can be longer (90s). Network/TLS/timeout outcomes are advisory skips, not PASS and not FAIL. If pip-audit reports fixable CVEs or exits with CVEs but no JSON report, the suite fails closed.

**npm install noise rule**: Runner-managed and Dockerfile dependency installs must pass `--no-audit --no-fund` to `npm ci` / `npm install` so repeated local and CI runs do not print funding/audit summaries. Dockerfile npm commands should also disable the npm update notifier. Child runners that invoke npm directly should use a repo-local npm cache and disable the npm update notifier when they own the subprocess environment. Keep `npm audit` as a separate explicit security step; do not rely on install-time audit output.

**Root child environment rule**: The root orchestrator sets repo-local defaults for Python/npm child-process caches (`PIP_CACHE_DIR`, `npm_config_cache`) under `tmp/runner-env/`, disables the npm update notifier, and forces UTF-8 Python output. Do not override `DOTNET_CLI_HOME` or `NUGET_PACKAGES` by default: local/offline runs should keep using standard .NET/NuGet behavior unless the caller explicitly chooses another location. Explicit caller-provided environment variables still win.

The invariant is unit-tested in `tests/unit/test_runner_step_result.py` in both Console Client and Test Client:
- `test_semgrep_parse_failure_sets_warn_not_fail` — parse failure must set `warn=True`
- `test_counter_mixed_suite_warn_does_not_cause_suite_fail` — `warned > 0` with `failed = 0` must still pass

**Summary line format**: `Result: PASS  passed=12  warned=1  failed=0  skipped=1`

The Test Client additionally prints `incomplete=N` and can report
`Result: INCOMPLETE` with exit code 6 when execution did not prove the required
claimed scope. This is distinct from a failed step and must not be counted as
PASS. See its [qualification glossary](../OPC_UA_Clients/Release2/IJT_Test_Client/docs/REPORT_GLOSSARY.md#controller-qualification-disposition).

These counts are **runner steps** (lint, unit stage, live stage, …), not individual tests. The Test Client reports unique live test totals and per-Conformance-Unit test counts separately, after its `Result:` line and in its target-server summaries (see [test-results.md](../OPC_UA_Clients/Release2/IJT_Test_Client/docs/test-results.md#test-counts-runner-steps-vs-live-tests-vs-cus)). Keep the `Result:` line format stable because the root runner parses it.

Docstring coverage (`interrogate`) thresholds — calibrated against real codebase with venvs excluded:

| Project | `fail-under` | Notes |
|---------|-------------|-------|
| Console Client | 25% | Honest floor; tests included in scan |
| Web Client | 42% | Honest floor; tests included in scan |
| Test Client | 65% | Higher bar; source is well-documented |

---

### Windows Temp Directory Notes

On Windows, pyfakefs and pytest can leave directories with restricted ACLs that survive test teardown.
Built-in protections already in place:

| Protection | Mechanism |
|-----------|-----------|
| `_force_rmtree(path)` | All 7 runners + 2 setup scripts — `shutil.rmtree(onexc=...)` with `os.chmod` retry for read-only files |
| `[tool.mypy] exclude` | Skips `pytest-cache-files-*` before mypy walks into them |
| `norecursedirs` | pytest never collects from `pytest-cache-files-*` or `tmp` |
| `-p no:cacheprovider` (all 3 Python clients) | Prevents `pytest-cache-files-*` creation entirely |
| `.dockerignore` | `tests/fixtures/tmp/` excluded from Docker build context |
| Project-local basetemp | All Python clients write to `tmp/pytest/` instead of system temp |

If a directory is owned by a different OS user (e.g. a CI service account), `_force_rmtree` cannot remove it —
Windows requires owner rights or `SeBackupPrivilege` for deletion.  Use `takeown` + `icacls` as Administrator to
recover such directories.

---

### Manual Deep Clean

```bash
git clean -fdXn                                                              # preview first
git clean -fdX -e 'venv' -e '.venv*' -e 'node_modules' -e 'OPC_UA_IJT_Server_Simulator*'
```

`-X` removes only gitignored files — never touches committed or untracked files.

| Item | Why preserved |
|------|--------------|
| `venv/`, `.venv*` | Python environments — slow to recreate |
| `node_modules/` | npm cache — slow to recreate |
| `OPC_UA_IJT_Server_Simulator*` | Large extracted binary |

---

## Repo Structure

```
UA-for-Industrial-Joining-Technologies/
├── README.md                        # Project overview and links
├── SECURITY.md                      # GitHub security policy (must stay at root)
├── docs/
│   └── SKILLS.md                    # ← THIS FILE: root-level developer reference
├── run_all_tests.py                 # Root orchestrator — runs all project suites
├── renovate.json                    # Dependency update config
│
├── IJT_Documents/                   # Spec presentations and reference docs
│
├── OPC_UA_Servers/
│   └── Release2/                    # IJT Server Simulator (Windows + Linux binary + Docker)
│       ├── README.md                # End-user setup guide
│       ├── run_all_tests.py         # Server test runner (hadolint, trivy, smoke)
│       └── docs/SKILLS.md          # Server developer reference
│
└── OPC_UA_Clients/
    ├── Release1/
    │   └── IJT_Node_Client/         # Node.js OPC UA browser client
    │       ├── docs/SKILLS.md
    │       └── run_all_tests.py
    └── Release2/
        ├── README.md
        ├── IJT_Web_Client/          # ★ PRIMARY — Python + Node.js browser client
        │   ├── docs/SKILLS.md       # Web Client developer reference
        │   └── run_all_tests.py
        ├── IJT_Console_Client/      # Python console client
        │   ├── docs/SKILLS.md
        │   └── run_all_tests.py
        ├── IJT_Test_Client/         # OPC UA IJT specification test suite
        │   ├── docs/SKILLS.md
        │   └── run_all_tests.py
        ├── IJT_Performance_Client/  # High-scale multi-controller latency & diagnostic benchmark
        │   ├── docs/SKILLS.md
        │   └── README.md
        └── IJT_CSharp_Client/       # C# .NET OPC UA client
            ├── docs/SKILLS.md
            └── run_all_tests.py
```

---

## Sub-Project Summary

### IJT Web Client (`OPC_UA_Clients/Release2/IJT_Web_Client/`)
- **Stack**: Python 3.14+, asyncua pinned via pyproject.toml / uv.lock, Node.js 24.15+, Vitest, ESLint, Docker (base digest-pinned)
- **Tests**: Python unit (`tests/python/unit/`), JS unit (`tests/js/unit/` + Envelope unit tests via Vitest), and split live suites for Python OPC UA, Python WebSocket backend, Python WebSocket lifecycle, Playwright smoke, Playwright features, and Playwright regression. Each live/browser suite owns its own OPC UA/WS/UI ports; root Phase 2 splits Docker into `web-client-docker-unit` (in-image pytest+vitest) and `web-client-docker-smoke` (production compose readiness).
- **One test command**: `python run_all_tests.py`
- **Simulator**: `setup_project.py` / runner call shared `scripts/simulator_extract.py` (every present ZIP → own folder). Full clone or `OPCUA_SIMULATOR_EXE` / `OPCUA_SERVER_URL`.
- **Docker**: `python run_docker_setup.py` → Compose v2 + `down -v` (fresh `node_modules` volume); healthcheck = HTTP + real WebSocket upgrade (`docker_healthcheck.py`); root Phase 2 runs `web-client-docker-unit` then isolates production smoke on HTTP:3008 + WS:8011
- **Details**: read `OPC_UA_Clients/Release2/IJT_Web_Client/docs/SKILLS.md`

### IJT Console Client (`OPC_UA_Clients/Release2/IJT_Console_Client/`)
- **Stack**: Python 3.14+, asyncua pinned via pyproject.toml / uv.lock
- **Tests**: unit (`tests/unit/` — no server needed); live (`tests/live/` — calls `pytest.fail()` if server unreachable, no silent skips)
- **One test command**: `python run_all_tests.py` (auto-extracts present simulator ZIPs via `scripts/simulator_extract.py`, then auto-launches if needed)
- **Entry point**: `python setup_client.py --url="opc.tcp://..."`
- **Details**: read `OPC_UA_Clients/Release2/IJT_Console_Client/docs/SKILLS.md`

### IJT Test Client (`OPC_UA_Clients/Release2/IJT_Test_Client/`)
- **Stack**: Python 3.14+, asyncua pinned via pyproject.toml / uv.lock, pytest
- **Purpose**: OPC UA IJT specification test suite — validates server behavior against OPC 40450-1 / 40451-1 without implying formal certification
- **Tests**: specification tests (`specification_tests/` — require running OPC UA server); unit (`tests/unit/` — pure-logic helper coverage, no server needed)
- **One test command**: `python run_all_tests.py` (shared simulator extract + auto-launch when binary/ZIP present)
- **Details**: read `OPC_UA_Clients/Release2/IJT_Test_Client/docs/SKILLS.md`

### IJT Performance Client (`OPC_UA_Clients/Release2/IJT_Performance_Client/`)
- **Stack**: Python 3.14+, asyncua == 2.2.0, pyyaml, pytest, pytest-asyncio
- **Purpose**: Multi-controller latency and diagnostic benchmark client for controlled validation across 1 to 500+ endpoints. It reduces per-connection thread growth through process-sharded asyncio loops and computes result-transfer timing diagnostics ($T_{\text{end}} \to T_{\text{event}} \to T_{\text{client}}$). Scale conclusions require measured runs in the target environment.
- **Modular roles**: `colocated` (default, Profile A capacity), `serve-fleet` (publish inventory; `--advertise-host` for remote clients; stop via Ctrl+C or `--serve-for`), `client-only` (consume inventory for Profile B evidence). Claim intended vs achieved; delivery is a receive-callback observation, **not** NIC wire time. Schema v1 profiles remain supported; v2 adds role/claim/inventory/gates/report. Default in-flight trigger cap is **4** per worker (`--max-inflight 0` = unlimited). Failed required clock probes mark samples `INCOMPLETE`. The console and Markdown report open with Time (tightest true band: Under 100 ms, Under 200 ms, Under 500 ms, Over 500 ms) and Action (`No Action Needed`, or `Action Needed` when a set limit is missed, results are missing, or the quality gate failed). A one-computer run says the client and the servers shared that computer. Client Busy Time is the loop-lag detail. The classifier still stores legacy labels `OK`, `INFORMATION`, and `ACTION NEEDED`; colocated `LOCAL_HOST_CPU` is `INFORMATION` and is shown as `No Action Needed` unless a limit or an integrity check failed. Sections after the headline remain Run Size, Result Latency, and Detail. User-facing setup: client `README.md`. Full model for people and tools: `docs/PERFORMANCE_GUIDE.md`. Engineering contract: client `docs/SKILLS.md`.
- **Execution**: CLI (`python -m ijt_performance_client --config profiles/single_server.yaml`), `python run_fleet.py --profile profiles/work_pc_colocated.yaml`, importable SDK (`from ijt_performance_client import OpcUaClientPool`).
- **Tests**: unit (`tests/unit/` — latency math, config validation, root-cause attribution, claims/inventory, load/session policy); live (`tests/live/` — live controller benchmark on port 40485). One command: `python run_all_tests.py --phase1` (no server).
- **Details**: read `OPC_UA_Clients/Release2/IJT_Performance_Client/README.md` and `docs/PERFORMANCE_GUIDE.md`

### IJT CSharp Client (`OPC_UA_Clients/Release2/IJT_CSharp_Client/`)
- **Stack**: C# .NET 10+, OPC Foundation UA SDK, xUnit, Moq, coverlet
- **Purpose**: C# reference OPC UA IJT client — events, results, assets, joining process, and joint management
- **Architecture**: `JoiningSystem` holds `ISession` (OPC UA SDK) directly; no wrapper. `IJoiningSystem` is the interface for management classes and Moq mocks. `IjtSession`/`IIjtSession` do not exist.
- **Tests**: xUnit unit tests + live integration tests (skipped unless `OPCUA_SERVER_URL` or `OPCUA_SIMULATOR_EXE` is set)
- **One test command**: `python run_all_tests.py` (dotnet build + test + NuGet CVE scan)
- **Details**: read `OPC_UA_Clients/Release2/IJT_CSharp_Client/docs/SKILLS.md`

### IJT Node Client (`OPC_UA_Clients/Release1/IJT_Node_Client/`)
- **Stack**: Node.js 24.15+, node-opcua, Socket.io, Vitest, Playwright
- **Purpose**: Node.js + browser OPC UA IJT client (Release 1)
- **One test command**: `python run_all_tests.py` (quiet npm ci + vitest + eslint + explicit npm audit)
- **E2E tests**: 27 Playwright specs in `tests/e2e/` — skip gracefully in CI (no server); run locally with `node index.js` then `npx playwright test`
- **Details**: read `OPC_UA_Clients/Release1/IJT_Node_Client/docs/SKILLS.md`

---

## OPC UA IJT Server (Simulator)

- **Default endpoint**: `opc.tcp://localhost:40451`
- **Location**: `OPC_UA_Servers/Release2/` — Windows installer ZIP + Linux binary ZIP + smoke tests
- **Start (Windows)**: run `opcua_ijt_demo_application.exe` as Administrator
- **Start (Linux)**: `chmod +x opcua_ijt_demo_application && ./opcua_ijt_demo_application`
- **Start (Docker)**: `docker compose up` from `OPC_UA_Servers/Release2/`
- **Smoke tests**: `python OPC_UA_Servers/Release2/tests/smoke_test.py` — 10 checks, fails fast if asyncua missing; pass `--junitxml PATH` to emit JUnit XML for CI reporting
- **Key simulation methods** (all require boolean `IsSimulated` argument):
  - `SimulateResults` — single tightening result
  - `SimulateBulkResults` — multiple results, sent one by one in detached thread
  - `SimulateEvents` — system events
- **UaExpert config**: `IJT_LOCAL_SIMULATOR.uap` (read-only reference; do not modify)
- **Details**: read `OPC_UA_Servers/Release2/docs/SKILLS.md`

### Server Environment Variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `OPCUA_SERVER_PORT` | `40451` | Override port — used by CI to run parallel isolated instances |
| `OPCUA_HOSTNAME` | `localhost` | Override advertised hostname — used for Docker with remote clients |

---

## CI/CD

**Workflows**: `.github/workflows/ci.yml`, `.github/workflows/integration.yml`, `.github/workflows/publish-public-reports.yml`, and `.github/workflows/codeql.yml` (all at **repo root**)

### CI (`ci.yml`) — triggers on every push/PR to `main`
| Job | What it tests |
|-----|--------------|
| `web-client-python` | Web Client Python Phase 1 runner: unit/type/security/audit checks and timing artifacts |
| `web-client-js` | Web Client JavaScript Phase 1 runner: Vitest, ESLint, stylelint, npm audit, and timing artifacts |
| `console-client` | Python unit tests (`tests/unit/`), Bandit, Ruff, mypy |
| `node-client` | JS unit tests, ESLint, npm audit |
| `docker-smoke` | Web Client Docker: in-image pytest+vitest, then production image compose smoke |
| `test-client` | pytest unit tests (`tests/unit/`) + Bandit, Ruff, mypy |
| `csharp-unit` | dotnet restore (locked mode) + build (`-warnaserror`) + xUnit unit tests (`Category!=Live`, `--blame-hang 60s`) + format check (`dotnet format --verify-no-changes`) |
| `csharp-vuln` | NuGet vulnerability scan (`--vulnerable --include-transitive`); fails on known CVEs |
| `server-smoke-windows` | Windows native EXE smoke test (port 40451) |
| `actionlint` | GitHub Actions syntax/static validation for workflow changes (configured in `.github/actionlint.yaml`); local root runner SKIPs if the Go binary is absent |
| `zizmor` | CI: SARIF upload (job does not fail on findings). Local: root `.venv` from `uv.lock`; FAIL on sync, High/Critical, or tool/parse errors. Detail: [DEVELOPMENT.md](DEVELOPMENT.md#what-is-handled-automatically) |
| `pre-commit` | Runs `.pre-commit-config.yaml` on all files (npm-backed JS hooks skipped because dedicated JS jobs own them) and runs all repo-root Python tests (`pytest tests/`) with JUnit verification |
| `report` | Downloads all artifacts · writes summary table to Actions Summary with full pass · fail · skip counts · coverage/threshold cells from each client gate · failed-test detail (suite, test, message) and `::error` annotations parsed from the JUnit XML · skip-budget and coverage-threshold warnings · artifact sanity gate warns on missing XMLs · exports `timing-results/summary.md` and appends the 3-line Public Portal link bar on `main` runs |
| `publish-public-report` | Runs on `main` pushes (`github.event_name != 'pull_request' && github.ref == 'refs/heads/main'`) after `report`; calls `/.github/workflows/publish-public-reports.yml` (`workflow_slug: ci`) to publish the executive summary, sanitized per-job/step console logs, and downloadable XML/JSON files to `/runs/<run_id>/` and `/latest/ci/` |

Runtime: ~5–7 minutes. Python 3.14, Node.js 24, .NET 10 everywhere.
Action versions: `checkout@v6`, `setup-python@v6`, `setup-node@v6`, `setup-dotnet@v5`, `upload-artifact@v7`, `download-artifact@v8`
All jobs have explicit `timeout-minutes` (5–30 min) and least-privilege `permissions` (`contents: read`; `actions: read` only for the report jobs). No job needs `checks: write` because test results are reported through the repo's own summary scripts, not the Checks API.
Connection-layer Web Client JavaScript is linted with a scoped security guard:
`Math.random()` is forbidden in `connection-manager.mjs` and future
`connection/auth/**`, `connection/token/**`, and `connection/nonce/**` modules;
connection/session identifiers use Web Crypto (`crypto.randomUUID()` /
`crypto.getRandomValues()`) instead. Existing non-security uses such as
WebSocket retry jitter stay allowed outside the guard.

### CodeQL (`codeql.yml`) — triggers on every push/PR to `main` + weekly
Advanced Setup (GitHub Default Setup disabled). Uses `security-extended` queries.
| Language | Build method | Notes |
|----------|-------------|-------|
| C# | `dotnet build` (manual) | Types/ generated code excluded via `paths-ignore` in `codeql-config.yml` |
| Python | autobuild | venv, node_modules, __pycache__ excluded |
| JavaScript | autobuild | node_modules excluded |

### Port Ownership

| Job | Workflow | Port | Protocol |
|-----|----------|------|----------|
| `csharp-unit` | `ci.yml` | — | No server (unit tests only) |
| `csharp-vuln` | `ci.yml` | — | No server (NuGet scan only) |
| `server-smoke-windows` | `ci.yml` | 40451 | Windows native EXE (server self-test) |
| `server-smoke-docker` | `integration.yml` | 40451 | Docker Linux (server self-test) |
| `server-linux-package-smoke` | local root runner | 40465 | Docker image built from Linux package ZIP |
| `web-client-live-opcua-direct` | local root runner + `integration.yml` | OPC UA 40463 | Direct Python OPC UA and method tests |
| `web-client-live-websocket-api` | local root runner + `integration.yml` | OPC UA 40466 / WS 8002 | Python WebSocket backend contract and integration tests |
| `web-client-live-websocket-connection` | local root runner + `integration.yml` | OPC UA 40467 / WS 8003 | WebSocket lifecycle tests isolated from backend contract tests |
| `web-client-e2e-smoke` | local root runner + `integration.yml` | HTTP 3004 | Playwright smoke project; GitHub Integration runs it inside the owned `ghcr.io/.../ijt-browser-ci` image from the reviewed `image-pin.json` digest under `docker run --network=none` |
| `web-client-e2e-features` | local root runner + `integration.yml` | OPC UA 40469–40472 / WS 8005–8008 / HTTP 3005 | Playwright feature specs with owned browser/backend/server workers; GitHub Integration uses two Browser Features shards with one Playwright worker per shard inside the owned `ijt-browser-ci` image under `docker run --network=none`; local runs keep the four-worker pool |
| `web-client-e2e-regression` | local root runner + `integration.yml` | OPC UA 40480 / WS 8010 / HTTP 3006 | Playwright regression spec; GitHub Integration runs it inside the owned `ijt-browser-ci` image under `docker run --network=none` |
| Web Client — Browser Compatibility Smoke | Web runner + `web-client-compatibility-smoke.yml` | OPC UA 40468 / WS 8004 / HTTP 3007 | Scheduled/manual smoke for audited browser file surfaces; current matrix runs `windows-latest` / `msedge` |
| `web-client-docker-unit` | local root runner + CI `docker-smoke` / System Tests `webclient-docker` | Docker `--target test` | In-image pytest (`not checkout_hygiene`) + vitest; catches packaging-only failures host Phase 1 cannot see |
| `web-client-docker-smoke` | local root runner | HTTP 3008 / WS 8011 | Web Client production Docker image/readiness smoke with isolated host ports and scoped Compose project |
| `int-testclient` | `integration.yml` | **40462** | Windows native EXE |
| `live-webclient` | `integration.yml` | **40463/40466/40467** | Windows native EXE for non-browser Web Client live suites |
| `live-webclient-browser` | `integration.yml` | **40469–40472 / 40480** | `ubuntu-latest` host runner; suites execute **inside** the owned `ghcr.io/umati/ua-for-industrial-joining-technologies/ijt-browser-ci` image from the reviewed `image-pin.json` digest under `docker run --network=none`; Chromium, Linux system libraries, Python 3.14, and Node 24 are baked into the image; the Linux simulator binary comes from the mounted checkout |
| `live-console` | `integration.yml` | **40461** | Windows native EXE |
| `csharp-live` | `integration.yml` | **40464** | Fixture-owned Windows native EXE; scheduled, manual, and applicable push/PR runs |

Root-level `python run_all_tests.py` includes `server-smoke` in default Phase 2 so local full validation exercises the native/default server package path on port 40451. When Docker is running, it also runs `server-linux-package-smoke` on port 40465 to build the Docker image from the Linux ZIP package and smoke-test it, plus `web-client-docker-unit` (in-image pytest+vitest) and `web-client-docker-smoke` (production image readiness). Root-runner Docker smoke uses isolated host ports 3008/8011 and a scoped Compose project so it can run beside other Web Client suites. If Docker is unavailable, the root runner marks those Docker suites skipped instead of launching child runners that would fail on Docker daemon startup. Set `IJT_DOCKER_BUILD_TIMEOUT` for cold image builds or `IJT_DOCKER_COMPOSE_WAIT_TIMEOUT` for slow first container startup.
The root runner splits Web Client live/browser validation by test type instead
of using one broad Web Client live suite. Python OPC UA, Python WebSocket
backend, Python WebSocket lifecycle, Playwright smoke, Playwright features, and
Playwright regression are separate suites with owned service ports. Docker
coverage is split into `web-client-docker-unit` and `web-client-docker-smoke`
when Docker is running.
The Playwright feature suite can parallelize across four owned backend/server
pairs for local/manual validation. Worker 0 uses the base ports, and workers
1–3 use the next contiguous ports, so browser workers never share a WebSocket
backend or OPC UA simulator. CI Browser Features intentionally defaults to one
Playwright worker per GitHub shard to avoid double parallelism: GitHub already
splits Browser Features into two shards, so each shard gets a single isolated
backend/server pair unless `IJT_PLAYWRIGHT_FEATURE_WORKERS` explicitly
overrides it.
GitHub integration runs the same Web Client live/e2e suites through the root
runner matrix, split by execution surface. The non-browser Web Client live
suites stay on `windows-latest` because they validate Python/backend behavior
against the Windows simulator package. All `web-client-e2e-*` Playwright suites
run `python run_all_tests.py --suite` **inside** the owned
`ghcr.io/umati/ua-for-industrial-joining-technologies/ijt-browser-ci`
image, digest-pinned via the reviewed
`.github/docker/ijt-browser-ci/image-pin.json`, and started with
`docker run --network=none`.
Chromium, its Linux system dependencies, the locked `@playwright/test`
version, the Python 3.14 toolchain, and the Node 24 toolchain are all
baked into the image — the host runner never reaches `npx playwright install
chromium --with-deps`. The job
deliberately does NOT declare a job-level `container:` image because
GitHub creates container-job runtimes before any workflow step runs, so
a registry pull failure (transient MCR outage, network reroute, etc.)
would take the whole job down with no in-job retry, fallback, or
diagnostics possible. Browser Features remains split into two Playwright
shards; CI defaults to one feature worker per shard, while local root runs keep
the default four-worker feature pool. Feature-suite inner timeouts are owned by
the Web Client runner (`IJT_PLAYWRIGHT_FEATURE_TIMEOUT`, default 600s), while
the root runner uses a larger outer guard (`IJT_WEB_E2E_FEATURES_TIMEOUT`,
default 1200s) so the child runner can emit Playwright artifacts and timing
JSON before the root process terminates the lane. Timeout-killed feature runs
may retry once with a single worker; assertion failures are never retried into
green.
Browser E2E app fixtures seed a test-local `LOCAL` endpoint with
`autoconnect=true`, then wait for the backend-backed app-ready marker before
using endpoint tabs. Servers E2E remains deliberately non-autoconnect and
seeds/restores its own isolated connection points so personal runtime
`connectionpoints.json` entries cannot leak into CI.
The separate `web-client-compatibility-smoke.yml` workflow is the
Web Client — Browser Compatibility Smoke detection layer. It runs only on
schedule/manual dispatch with a matrix that currently contains one cell:
`windows-latest` / `msedge`.
It executes exactly the two audited specs: Result bundle import through the
visible file chooser path and Result bundle JSON export through browser
download handling. It is non-blocking because it is not a required
branch-protection check; the test step itself still fails red and opens or
updates the stable issue key
`[Web Client Compatibility Smoke] windows-latest / msedge`.
Joint Demo feature tests wait for the active `ProductInstanceUri` to resolve
before calling demo methods; the Web UI does not fire Joint Demo methods while
only a bundled sample Settings URI is available.
The Web Client Methods screen groups methods by domain: Simulations, Asset
Management, Joining Process Management, Joint Management, and Result
Management. Simulations contains `Simulate Results` and `Simulate Events and
Conditions` child sections. Backend-served method metadata controls grouping
hints and smart defaults such as prefilling `ProductInstanceUri` from live Tool
discovery, then Settings fallback, while keeping method arguments visible.
Per-method scalar values can be saved and restored locally without replaying
structured entity references. Methods results are expected to remain fully
inspectable as formatted JSON payloads in
the UI.
Endpoint headers must identify the target with a visible `Endpoint` label and
high-contrast URL treatment beside the derived readiness pill. Preserve the
full URL in the native title and `data-opcua-endpoint-url` hook so long targets
remain inspectable and browser automation has a durable semantic selector.

> Release 1 Node Client always uses 40451 (fixed — no dynamic port support).
> Server self-tests (smoke) correctly use 40451 — they test the server in its native configuration.
> All Release 2 client jobs now use dedicated isolated ports.

### Integration (`integration.yml`) — nightly + path-triggered
Triggers include `OPC_UA_Servers/**`, all Web Client files, `IJT_Test_Client/**`, Console Client live/deps, `IJT_CSharp_Client/**`, and workflow file changes, alongside scheduled and manual runs.
| Job | What it tests |
|-----|--------------|
| `server-smoke-docker` | Full Docker build + server smoke (10/10) |
| `webclient-docker` | Web Client Docker test image (Python unit + JS unit) + HTTP:3000 production health |
| `int-testclient` | Windows live: Test Client full suite against server on port 40462 |
| `live-webclient` | Windows live matrix: root-runner Web Client live/e2e suites with owned services and per-suite artifacts |
| `live-console` | Windows live: Console Client live tests — server on port 40461 |
| `csharp-live` | C# xUnit live tests against a fixture-owned Windows simulator on port 40464; production result-delivery and channel-reconnect cases must both report Passed, not missing or skipped |
| `report` | Downloads integration artifacts and publishes pass/fail/skip totals, test-count deltas from `tests/baselines/integration-test-counts.json`, non-failing skip/test drift warnings, per-job wall-clock durations from the current run jobs API, split Web live/browser rows, and Browser Features / C# Live timing tables · exports `timing-results/summary.md` and appends the 3-line Public Portal link bar on `main` runs |
| `publish-public-report` | Runs on `main` runs (`github.event_name != 'pull_request' && github.ref == 'refs/heads/main'`) after `report`; calls `/.github/workflows/publish-public-reports.yml` (`workflow_slug: integration`) to publish the executive summary, sanitized per-job/step console logs, `report.html`, and `report.xlsx` to `/runs/<run_id>/` and `/latest/integration/` |

### Public Observability Portal (`publish-public-reports.yml`)
- **Purpose**: Gives anonymous readers the same CI and System Tests job summaries that GitHub Actions shows to signed-in users, at `https://umati.github.io/UA-for-Industrial-Joining-Technologies/`. Entry points are Runs, CI, and System Tests. The Excel workbook stays on the System Tests page. `GITHUB_STEP_SUMMARY` is per step, so the summary script also writes `timing-results/summary.md`; a later step must not copy the empty per-step file over it.
- **Modules**: `reporting/public_portal.py` and CLI `scripts/reporting/build_public_portal.py`.
- **Scope & Security**: Strictly restricted to `ci` and `integration` workflows on `main` (and `v*` tags); `internal-private-envelope.yml` and unmerged `pull_request` runs are hard-blocked in code and enforced by `tests/reporting/test_workflow_contracts.py`. Console logs are scrubbed of ANSI/terminal escape sequences and credential patterns (`ghp_*`, `github_pat_*`, `Bearer`/`Authorization:` headers, git `extraheader` auth, JWTs, URL credentials, `sig=`/`token=` query secrets such as Azure SAS URLs, AWS keys, private-key blocks). Job-log downloads follow the GitHub API 302 redirect over HTTPS only and strip `Authorization` when the host changes. `run_id` must match `^[A-Za-z0-9_-]{1,64}$` (no path traversal), and the embedded `report.html` iframe is sandboxed.
- **Branch Safety**: The git token is passed via a masked `http.extraheader`, never embedded in a remote URL. `git ls-remote --exit-code` result `2` (branch missing) initializes a fresh site; any other non-zero code (network/auth error) aborts the job so the 50-run history is never force-pushed away.
- **Run Status & Backfill**: Conclusion defaults to `auto` (`--conclusion` / `PORTAL_CONCLUSION`): derived from harvested jobs (`failure`, `timed_out`, `action_required`, `startup_failure` → failed), then `timing.json` jobs, then the summary banner. The portal's own `🌐 Publish Public …` jobs are excluded from harvesting. Manual `workflow_dispatch` backfills (`target_run_id`, optional `target_run_number`) take run number / SHA / branch from the target's `timing.json`, and `/latest/<slug>/` stays on the newest run that was not cancelled. A cancelled run remains in the Runs list and does not replace Latest; the rollup job failing only because a needed job was cancelled counts as cancelled.
- **Storage & Retention**: Force-pushes a single squashed orphan commit (`depth=1`) to `public-reports-state` under serialized concurrency (`group: public-observability-portal-publish`, `cancel-in-progress: false`), retaining the newest 50 `main` runs + `v*` release tags (capped at 600 MB) so `.git/objects/pack` never bloats.

Runtime: ~10–15 minutes (int-testclient, live-webclient matrix jobs, live-console, csharp-live all run in parallel). Web Client GUI/JS changes now trigger integration because the live matrix includes Playwright smoke/features/regression suites.
Use the report timing tables for CI performance decisions: Browser Features comes from Web Client `timing-latest.json` artifacts, and C# Live comes from `results-csharp-live/tests.trx` per-test durations.
The `Job Durations` section is best-effort and non-failing; it uses the GitHub Actions jobs API for the current run, marks the longest completed job, and excludes the report job itself because a report cannot measure its own completed duration.
Update `tests/baselines/integration-test-counts.json` manually in a normal code review when an intentional suite count or expected skip-count change lands; drift is reported loudly but never fails the report job.
Skip tolerance is zero by default; only high-volume or matrix-aggregated live suites get a small explicit tolerance so routine skip churn stays visible without hiding real drift. Web live and browser artifacts are tracked separately as `wc_live` and `wc_browser`, so any new XML-producing Web matrix row must update the matching baseline in the same review.
All jobs have explicit `timeout-minutes` (5–45 min) and `permissions: contents: read`.

---

## Key Technical Decisions

| Decision | Reason |
|----------|--------|
| asyncua pinned in client `pyproject.toml` / `uv.lock` | Follow [the shared Python dependency policy](DEVELOPMENT.md#shared-python-toolchain-and-asyncua-policy). The current exact pin is `2.2.0` |
| Common Python development tools | Keep `pytest`, `mypy`, `ruff`, `bandit`, and `pip-audit` aligned across all four Python clients. Renovate updates them in one monthly reviewed group |
| Modern DataTypeDefinition loading only | Web, Console, Test, and Web live clients all use the shared `load_ijt_type_definitions()` policy; do not restore deprecated OPC Binary dictionary loading |
| Generated-type round-trip guard | Regression tests and the shared session policy verify `Annotated[..., "AllowSubtypes"]` round trips for Variant (`ua.Number`) and ExtensionObject fields. Bare numeric values use asyncua 2.2.0 natively. A behavior-gated minimal adapter preserves `Annotated` metadata when structured decoding fails |
| Shared enum-aware connection-state policy | asyncua 2.x exposes enum-backed client/socket states; all clients use `is_client_connected()` with `has_session` and `UaClientState.CONNECTED`, never local string comparisons against `protocol.state` |
| Serialized, idempotent client lifecycle | Web/Console connect and cleanup paths are locked; repeated healthy endpoint connects are reused, browser closure cancels in-flight Web retries, and every partial main/subscription connect is disconnected before references are cleared |
| Subscribe events on Server node, not method nodes | Subscribing on individual nodes causes `BadNoSubscription` under load |
| Use provided Python only in pre-isolated environments (`IS_DOCKER=true` or `GITHUB_ACTIONS=true`) | Docker and GitHub Actions already provide isolation; local runs use IJT-owned venvs |
| Root `scripts/` owns shared runtime policy | `scripts/opcua_session_policy.py` is the single canonical cross-client session and native binary-contract verifier, copied into `/app/scripts` in flattened Web Docker images with no cross-client mounts |
| `Python/network_utils.py` canonical | Shared network helpers live in this module; all imports use `from Python.network_utils import ...` |
| `ruff target-version = "py313"` (not py314) | ruff 0.15.x bug #24041: `ruff format` with py314 strips parens from `except (A, B):` → Python 2 syntax. py313 is the workaround; guard test `test_ruff_format_guard.py` in Console + Test Client unit suites catches any regression. Restore to py314 once upstream fixes #24041 |
| No custom EventFilter | Full `ResultDataType` payload arrives in event without custom filter |
| C# live-test sync OPC UA calls wrapped in hard timeouts | `BrowseChild`, `Subscribe`, `CallMethod`, and `Unsubscribe` are synchronous and can stall under server load; guarded `Task.WhenAny` timeouts prevent test-host hangs |
| `JoiningSystem.DisposeAsync` cleanup guard timeout | Management-object dispose calls can perform synchronous network operations; timeout-bounded cleanup (8s management + 10s session close) avoids indefinite teardown stalls |
| Console live tests override coverage gate (`--cov-fail-under=0`) | Live tests intentionally exercise a narrow surface against a live server; global unit-test coverage threshold should not fail live stage |
| `pre-commit` as sole hook manager (no Husky) | Polyglot monorepo best practice — one hook manager for all languages. `pre-commit` handles Python + JS + YAML + TOML uniformly, and JS linting is wired via `npm --prefix` local hooks in `.pre-commit-config.yaml`. Do not add a second hook manager for subprojects. |
| `coverlet.runsettings` passed via `--settings` in CI | Without `--settings`, `ExcludeByNamespace` (UAModel, Program) and `[GeneratedCode]` exclusions are ignored — auto-generated code inflates C# line count and deflates coverage % |
| `playwright/test` import (not `@playwright/test` package) | Node Client has `playwright` (not `@playwright/test`) in `package.json`. `playwright` exposes the same test API at `playwright/test`. Avoids adding a second overlapping Playwright package. |
| `pytest_sessionfinish` cleanup hook in Web Client `conftest.py` | `__pycache__` and `tmp/pytest` created by direct `pytest` invocations are cleaned up post-session even when `run_all_tests.py` is not used. Keeps project tree clean on every run path. |

---

## Documentation Index (All Files)

Documentation scope rule: keep public `README.md` files focused on quick setup,
run, and basic test commands. Put private-module behavior, CI internals,
security workflow details, and troubleshooting policy in `docs/SKILLS.md`,
project `docs/SKILLS.md`, and `docs/TEST_TIERS.md`.

| Path | Covers |
|------|--------|
| `docs/SKILLS.md` (this file) | Repo-level developer reference, sub-project summary, CI/CD |
| `docs/TEST_TIERS.md` | Test tier policy, skip/fail standards, per-client port table, server isolation design |
| `OPC_UA_Servers/Release2/docs/SKILLS.md` | Server start/stop, simulation methods, smoke tests, env vars |
| `OPC_UA_Clients/Release2/IJT_Web_Client/docs/SKILLS.md` | Full Web Client context, file map, bugs, Docker, CI, health check |
| `OPC_UA_Clients/Release2/IJT_Web_Client/docs/DEVELOPMENT_GUIDE.md` | Development workflow and guidelines |
| `OPC_UA_Clients/Release2/IJT_Web_Client/docs/guides/ijt-support-guide.md` | JS core library contracts |
| `OPC_UA_Clients/Release2/IJT_Web_Client/docs/guides/models-guide.md` | JS model layer |
| `OPC_UA_Clients/Release2/IJT_Web_Client/docs/guides/result-model-guide.md` | Result model hierarchy |
| `OPC_UA_Clients/Release2/IJT_Web_Client/docs/guides/views-guide.md` | UI views and screens |
| `OPC_UA_Clients/Release2/IJT_Web_Client/docs/skills/simulate-single-result-caller.md` | Simulate single result workflow |
| `OPC_UA_Clients/Release2/IJT_Web_Client/docs/skills/endpointgraphics-tab-adder.md` | Adding endpoint graphics tabs |
| `OPC_UA_Clients/Release2/IJT_Web_Client/docs/skills/associated-entities-interpreter.md` | Associated entities interpretation |
| `OPC_UA_Clients/Release2/IJT_Console_Client/docs/SKILLS.md` | Console Client context, patterns, test commands, method call examples |
| `OPC_UA_Clients/Release2/IJT_Test_Client/docs/SKILLS.md` | Test Client specification test suite, test structure, markers |
| `OPC_UA_Clients/Release2/IJT_Test_Client/docs/test-results.md` | Report locations, Excel sheets, status meanings, skip categories |
| `OPC_UA_Servers/Release2/docs/opc-ua-server-context.md` | Address space map, namespaces, event hierarchy, server limitations |
| `OPC_UA_Clients/Release2/IJT_CSharp_Client/docs/SKILLS.md` | C# client architecture, test commands, Softing SDK DLL integration |
| `OPC_UA_Clients/Release1/IJT_Node_Client/docs/SKILLS.md` | Node Client architecture, socket protocol, test commands |
| `OPC_UA_Clients/Release2/IJT_Performance_Client/docs/SKILLS.md` | Performance Client developer guide: process sharding, async multiplexing, latency model, attribution heuristics |
| `OPC_UA_Clients/Release2/IJT_Performance_Client/docs/PERFORMANCE_GUIDE.md` | Authoritative Performance & Benchmarking Guide: latency breakdown, architecture, clock skew calibration, profiles, and reports |
