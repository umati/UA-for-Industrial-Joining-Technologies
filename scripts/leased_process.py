"""Keep runner leases alive for the lifetime of the actual pytest interpreter."""

from __future__ import annotations

import json
import os
import runpy
import sys
from contextlib import ExitStack
from pathlib import Path

from runner_ownership import resource_lock


def _validate_handoff() -> None:
    targets = json.loads(os.environ.get("IJT_RUN_TARGET_TOKENS", "{}"))
    for path, expected in targets.items():
        if Path(path).read_bytes()[1:].decode("ascii") != expected:
            raise RuntimeError(
                "The controller campaign was replaced before this test process started."
            )
    environment = json.loads(os.environ.get("IJT_RUN_ENVIRONMENT", "{}"))
    if (
        environment
        and Path(environment["path"]).read_text(encoding="utf-8") != environment["content"]
    ):
        raise RuntimeError("The shared environment changed before this test process started.")


def main() -> None:
    paths = json.loads(os.environ["IJT_RUN_LEASES"])
    if not isinstance(paths, list) or not paths or not all(isinstance(path, str) for path in paths):
        raise ValueError("IJT_RUN_LEASES must contain the campaign's shared lock paths.")
    with ExitStack() as leases:
        for path in paths:
            leases.enter_context(resource_lock(Path(path), shared=True))
        _validate_handoff()
        sys.path.insert(0, str(Path.cwd()))
        sys.argv = ["pytest", *sys.argv[1:]]
        if os.environ.get("IJT_ISOLATED_RUN_TMP"):
            cache = Path(os.environ["IJT_ISOLATED_RUN_TMP"]) / "pytest-cache"
            sys.argv.extend(["-o", f"cache_dir={cache}"])
        runpy.run_module("pytest", run_name="__main__")


if __name__ == "__main__":
    main()
