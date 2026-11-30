"""Cross-process ownership for local test runners."""

from __future__ import annotations

import errno
import hashlib
import ipaddress
import os
import socket
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit


class ResourceInUse(RuntimeError):
    """A cooperating process currently owns this resource."""


def _windows_lock(fd: int, *, shared: bool, unlock: bool = False) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    overlapped = Overlapped()
    if unlock:
        function = kernel.UnlockFileEx
        function.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(Overlapped),
        ]
        function.restype = wintypes.BOOL
        ok = function(handle, 0, 1, 0, ctypes.byref(overlapped))
    else:
        # CRT locking does not provide the cross-process shared leases needed here.
        function = kernel.LockFileEx
        function.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(Overlapped),
        ]
        function.restype = wintypes.BOOL
        ok = function(handle, 1 if shared else 3, 0, 1, 0, ctypes.byref(overlapped))
    if not ok:
        error = ctypes.get_last_error()
        if error == 33:
            raise ResourceInUse("Runner resource is already in use.")
        raise ctypes.WinError(error)


@contextmanager
def resource_lock(path: Path, *, shared: bool = False, timeout: float = 0) -> Iterator[None]:
    """Keep the stable file, but let the OS release ownership on process exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                if sys.platform == "win32":
                    _windows_lock(handle.fileno(), shared=shared)
                else:
                    import fcntl

                    fcntl.flock(
                        handle.fileno(),
                        (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB,
                    )
                break
            except (OSError, ResourceInUse) as exc:
                busy = isinstance(exc, ResourceInUse) or exc.errno in {
                    errno.EACCES,
                    errno.EAGAIN,
                    errno.EDEADLK,
                }
                if busy and time.monotonic() < deadline:
                    time.sleep(0.02)
                    continue
                if busy:
                    raise ResourceInUse(f"Runner resource is already in use: {path.name}") from exc
                raise RuntimeError(f"Cannot acquire runner ownership: {path}") from exc
        try:
            yield
        finally:
            handle.seek(0)
            if sys.platform == "win32":
                _windows_lock(handle.fileno(), shared=shared, unlock=True)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def target_identity(endpoint: str) -> tuple[str, int, tuple[str, ...]]:
    """Lock all resolved addresses so DNS names and numeric aliases intersect."""
    parsed = urlsplit(endpoint)
    host = (parsed.hostname or "").rstrip(".").lower()
    port = parsed.port
    if (
        parsed.scheme != "opc.tcp"
        or not host
        or port is None
        or not 1 <= port <= 65535
        or "<" in host
    ):
        raise ValueError(
            "Isolated runs require a configured opc.tcp endpoint with an explicit port."
        )
    try:
        addresses = set()
        for record in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            address = ipaddress.ip_address(record[4][0])
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            addresses.add(address.compressed)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot resolve isolated target {host}:{port}: {exc}") from exc
    if not addresses:
        raise ValueError(f"No addresses resolved for isolated target {host}:{port}.")
    keys = tuple(
        hashlib.sha256(f"{address}:{port}".encode()).hexdigest() for address in sorted(addresses)
    )
    return host, port, keys


def unique_directory(parent: Path, prefix: str = "") -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    while True:
        candidate = parent / f"{prefix}{uuid.uuid4().hex}"
        try:
            candidate.mkdir(exist_ok=False)
            return candidate
        except FileExistsError:
            continue


def environment_fingerprint(project: Path, python: Path) -> str:
    digest = hashlib.sha256(str(python.resolve()).encode())
    for name in ("pyproject.toml", "uv.lock"):
        digest.update(name.encode())
        digest.update((project / name).read_bytes())
    stat = python.stat()
    digest.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode())
    return digest.hexdigest()


@contextmanager
def claim_targets(directory: Path, keys: tuple[str, ...]) -> Iterator[list[Path]]:
    """Serialize claims, then allow only this campaign's children to share them."""
    from contextlib import ExitStack

    paths = [directory / f"target-{key}.lock" for key in keys]
    with ExitStack() as held:
        with resource_lock(directory / "target-claims.lock", timeout=5):
            with ExitStack() as probes:
                for path in paths:
                    probes.enter_context(resource_lock(path))
                generation = uuid.uuid4().hex.encode("ascii")
                for path in paths:
                    with path.open("r+b") as owner:
                        owner.seek(1)
                        owner.write(generation)
                        owner.truncate()
            for path in paths:
                held.enter_context(resource_lock(path, shared=True))
        yield paths


def leased_python_command(command: list[str], leases: str | None) -> list[str]:
    """Run pytest inside its lease holder rather than behind another launcher."""
    if not leases:
        return command
    index = 1
    while index < len(command):
        option = command[index]
        if option in {"-m", "--", "-"} or not option.startswith("-"):
            break
        if option.startswith(("-c", "-m")):
            return command
        index += 2 if option in {"-W", "-X", "--check-hash-based-pycs"} else 1
    if command[index : index + 2] == ["-m", "pytest"]:
        return [
            *command[:index],
            "-B",
            str(Path(__file__).with_name("leased_process.py")),
            *command[index + 2 :],
        ]
    return command
