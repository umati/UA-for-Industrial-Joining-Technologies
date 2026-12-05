# IJT Console Client Testing

Run the project test suite with:

```bash
python run_all_tests.py
```

Each runner invocation writes reports and coverage data under its own
`test-results/runs/<run-id>` directory and prints that path. Temporary files
are isolated under `tmp/runs/<run-id>`. A successful run removes its own
temporary workspace and keeps only the latest 20 isolated run result directories
unless `IJT_PRESERVE_TEST_ARTIFACTS=1`. Failed and interrupted runs retain their
temporary workspace for investigation.

Concurrent live runs must use distinct server ports. On Windows, auto-launched
live simulators stage under the system temporary directory (or
`IJT_SIMULATOR_TMP_DIR` when set) and write output to `simulator-<port>.log`
inside the run's results directory. Live and OPC UA security runs verify JUnit
XML counts and fail if the server cannot start or if zero tests pass. An
explicit `--junit-xml` path for unit or security tests overrides the isolated
report location, so concurrent callers must use different explicit paths.
