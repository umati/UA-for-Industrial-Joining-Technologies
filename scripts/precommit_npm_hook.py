#!/usr/bin/env python3
"""Run npm-backed pre-commit hooks with deterministic local dependencies."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from stat import S_IWRITE

REPO_ROOT = Path(__file__).resolve().parents[1]
_INSTALL_FLAGS = ("--no-audit", "--no-fund")
_MARKER_NAME = ".ijt-precommit-deps.sha256"
_WINDOWS_CACHE_MAX_AGE_DAYS = 7


def _npm_command() -> str:
    return shutil.which("npm.cmd") or shutil.which("npm") or "npm"


def _resolve_project(project: str) -> Path:
    project_dir = (REPO_ROOT / project).resolve()
    project_dir.relative_to(REPO_ROOT.resolve())
    return project_dir


def _dependency_hash(project_dir: Path) -> str:
    digest = hashlib.sha256()
    for name in ("package.json", "package-lock.json"):
        path = project_dir / name
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _bin_exists(project_dir: Path, name: str) -> bool:
    bin_dir = project_dir / "node_modules" / ".bin"
    candidates = (bin_dir / name, bin_dir / f"{name}.cmd", bin_dir / f"{name}.ps1")
    return any(path.exists() for path in candidates)


def _dependencies_current(project_dir: Path, required_bins: list[str]) -> bool:
    node_modules = project_dir / "node_modules"
    marker = node_modules / _MARKER_NAME
    if not node_modules.is_dir() or not marker.is_file():
        return False
    if marker.read_text(encoding="utf-8").strip() != _dependency_hash(project_dir):
        return False
    return all(_bin_exists(project_dir, name) for name in required_bins)


def _npm_cache_dir(project_dir: Path) -> Path:
    """Return an isolated npm cache path that stays within Windows MAX_PATH.

    npm's ``_cacache/content-v2/sha512/aa/bb/<128-hex>`` layout adds ~158 chars
    beneath ``npm_config_cache``; placing the cache inside deep repository trees
    on Windows exceeds the 260-char path limit and breaks ``npm ci`` renames.
    """
    if sys.platform == "win32":
        project_key = hashlib.sha256(str(project_dir.resolve()).encode("utf-8")).hexdigest()[:8]
        return Path(tempfile.gettempdir()) / "ijt-npm-cache" / project_key
    return project_dir / "tmp" / "precommit-npm-cache"


def _prune_stale_windows_caches(
    cache_root: Path,
    active_dir: Path,
    *,
    max_age_days: int = _WINDOWS_CACHE_MAX_AGE_DAYS,
) -> None:
    """Remove unused sibling temp npm caches older than ``max_age_days``."""
    if not cache_root.is_dir():
        return
    cutoff = time.time() - (max_age_days * 86400)
    active_resolved = active_dir.resolve()
    try:
        entries = list(cache_root.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.resolve() == active_resolved:
                continue
            if entry.stat().st_mtime >= cutoff:
                continue
            if entry.is_dir():
                _force_rmtree(entry)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            continue


def _npm_env(project_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    has_cache_override = any(k.lower() == "npm_config_cache" and v for k, v in env.items())
    if not has_cache_override:
        cache_dir = _npm_cache_dir(project_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            with contextlib.suppress(OSError):
                os.utime(cache_dir, None)
            _prune_stale_windows_caches(cache_dir.parent, cache_dir)
        env["npm_config_cache"] = str(cache_dir)
    if not any(k.lower() == "npm_config_update_notifier" for k in env):
        env["npm_config_update_notifier"] = "false"
    return env


def _force_rmtree(path: Path) -> None:
    def _on_exc(func, fpath, _exc):
        try:
            os.chmod(fpath, S_IWRITE)
            func(fpath)
        except OSError:
            pass

    for attempt in range(3):
        shutil.rmtree(path, onexc=_on_exc)
        if not path.exists():
            return
        if attempt < 2:
            time.sleep(0.2 * (attempt + 1))


def _run(cmd: list[str], project_dir: Path) -> int:
    return subprocess.run(  # noqa: S603
        cmd,
        cwd=str(REPO_ROOT),
        env=_npm_env(project_dir),
        check=False,
    ).returncode


def _ensure_dependencies(project_dir: Path, required_bins: list[str]) -> int:
    if _dependencies_current(project_dir, required_bins):
        return 0

    npm = _npm_command()
    node_modules = project_dir / "node_modules"
    if node_modules.exists():
        _force_rmtree(node_modules)

    rc = _run([npm, "--prefix", str(project_dir), "ci", *_INSTALL_FLAGS], project_dir)
    if rc != 0:
        return rc

    marker = project_dir / "node_modules" / _MARKER_NAME
    marker.write_text(f"{_dependency_hash(project_dir)}\n", encoding="utf-8")

    missing = [name for name in required_bins if not _bin_exists(project_dir, name)]
    if missing:
        print(
            f"ERROR: npm ci completed but required bin(s) are missing: {', '.join(missing)}",
            file=sys.stderr,
        )
        return 1
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project",
        required=True,
        help="Project directory relative to repository root",
    )
    parser.add_argument("--script", required=True, help="npm script name to run")
    parser.add_argument(
        "--required-bin",
        action="append",
        default=[],
        help="Executable expected in project-local node_modules/.bin after npm ci",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    project_dir = _resolve_project(args.project)

    for required in ("package.json", "package-lock.json"):
        if not (project_dir / required).is_file():
            print(f"ERROR: missing {project_dir / required}", file=sys.stderr)
            return 1

    rc = _ensure_dependencies(project_dir, list(args.required_bin))
    if rc != 0:
        return rc

    npm = _npm_command()
    return _run([npm, "--prefix", str(project_dir), "run", args.script], project_dir)


if __name__ == "__main__":
    raise SystemExit(main())
