"""
OPC UA Session Policy and Hygiene for High-Scale Operations.

Why does this module exist?
1. Session Timeouts:
   By default, many OPC UA clients disconnect if the server does not respond within 30 to 60 seconds.
   During high-stress testing of 500 controllers, temporary network hiccups or controller CPU spikes
   can cause sessions to drop. We configure a generous 10-minute (600,000 ms) timeout to keep connections stable.

2. Clean Disconnections:
   When disconnecting from 100+ servers quickly, closing sockets too fast without letting the server
   acknowledge the close can cause servers to run out of sessions ("BadTooManySessions"). We provide a
   safe disconnect helper with a brief settle delay.

3. Supported asyncua Runtime:
   The wheel declares asyncua >=2.2.0. This module rejects unsupported installed
   versions without changing asyncua internals or depending on repository files.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Annotated, Any, get_args, get_origin, get_type_hints

from asyncua import Client
from asyncua.ua import ua_binary, uatypes
from asyncua.ua.uaerrors import UaError
from packaging.version import InvalidVersion, Version

_PATCHED_MARKER = "_ijt_allow_subtypes_patched"

logger = logging.getLogger(__name__)

# Standard 10-minute session timeout (600,000 ms) for long test stability.
# The OPC UA session timeout is not the asyncua socket timeout. The library default
# request timeout is 4 seconds and the watchdog is 1 second; a busy event loop
# longer than that drops the session. Match the IJT Test Client: 120 s / 30 s.
DEFAULT_REQUESTED_SESSION_TIMEOUT_MS = 600_000
DEFAULT_CLIENT_TIMEOUT_S = 120.0
DEFAULT_WATCHDOG_INTERVAL_S = 30.0
DISCONNECT_SETTLE_DELAY_S = 0.2


@dataclass
class _NumericSubtypeProbe:
    Value: Annotated[uatypes.Number, "AllowSubtypes"] = dataclass_field(
        default_factory=lambda: ua_binary.ua.Variant(42, ua_binary.ua.VariantType.Int32)
    )


def _default_structured_probe() -> Any:
    return ua_binary.ua.EUInformation(
        NamespaceUri="urn:ijt:compatibility-probe",
        UnitId=42,
        DisplayName=ua_binary.ua.LocalizedText("IJT compatibility"),
        Description=ua_binary.ua.LocalizedText("Structured subtype probe"),
    )


@dataclass
class _StructuredSubtypeProbe:
    Value: Annotated[ua_binary.ua.EUInformation, "AllowSubtypes"] = dataclass_field(
        default_factory=_default_structured_probe
    )


def _is_annotated_number(uatype: object) -> bool:
    return get_origin(uatype) is Annotated and get_args(uatype)[:1] == (uatypes.Number,)


def _binary_contract_passes() -> bool:
    try:
        n_enc = ua_binary.to_binary(_NumericSubtypeProbe, _NumericSubtypeProbe())
        n_dec = ua_binary.from_binary(_NumericSubtypeProbe, ua_binary.Buffer(n_enc)).Value
        if not (
            isinstance(n_dec, ua_binary.ua.Variant)
            and n_dec.VariantType == ua_binary.ua.VariantType.Int32
            and n_dec.Value == 42
        ):
            return False
        inner = _default_structured_probe()
        bare = ua_binary.to_binary(ua_binary.ua.EUInformation, inner)
        s_enc = ua_binary.to_binary(_StructuredSubtypeProbe, _StructuredSubtypeProbe(Value=inner))
        if len(s_enc) <= len(bare):
            return False
        s_dec = ua_binary.from_binary(_StructuredSubtypeProbe, ua_binary.Buffer(s_enc)).Value
        return isinstance(s_dec, ua_binary.ua.EUInformation) and s_dec.UnitId == 42
    except (AssertionError, AttributeError, LookupError, TypeError, UaError, ValueError):
        return False


def _ensure_allow_subtypes_contract() -> None:
    if _binary_contract_passes():
        return
    if not getattr(ua_binary.get_safe_type_hints, _PATCHED_MARKER, False):
        orig_allow_subclass = ua_binary.type_allow_subclass
        orig_create_serializer = ua_binary.create_type_serializer
        orig_create_deserializer = ua_binary._create_type_deserializer

        def _patched_get_safe_type_hints(cls: type, extra_ns: dict[str, Any] | None = None) -> dict[str, Any]:
            localns = {k: v for k, v in cls.__dict__.items() if not isinstance(v, property)}
            if extra_ns:
                localns.update(extra_ns)
            return get_type_hints(cls, globalns=None, localns=localns, include_extras=True)

        def _patched_type_allow_subclass(uatype: Any) -> bool:
            if _is_annotated_number(uatype):
                return False
            return orig_allow_subclass(uatype)

        def _patched_create_type_serializer(uatype: Any) -> Any:
            if _is_annotated_number(uatype):
                return orig_create_serializer(uatypes.Number)
            return orig_create_serializer(uatype)

        def _patched_create_type_deserializer(uatype: Any, dataclazz: Any) -> Any:
            resolved, _is_opt = ua_binary.resolve_uatype(uatype)
            if _is_annotated_number(resolved):
                return orig_create_deserializer(uatypes.Number, dataclazz)
            return orig_create_deserializer(uatype, dataclazz)

        setattr(_patched_get_safe_type_hints, _PATCHED_MARKER, True)
        ua_binary.get_safe_type_hints = _patched_get_safe_type_hints  # type: ignore[assignment]
        ua_binary.type_allow_subclass = _patched_type_allow_subclass  # type: ignore[assignment]
        ua_binary.create_type_serializer = _patched_create_type_serializer  # type: ignore[assignment]
        ua_binary._create_type_deserializer = _patched_create_type_deserializer  # type: ignore[assignment]
        for cached_fn in (
            orig_create_serializer,
            orig_create_deserializer,
            getattr(ua_binary, "create_dataclass_serializer", None),
            getattr(ua_binary, "_create_dataclass_deserializer", None),
            getattr(ua_binary, "_create_uatype_deserializer", None),
        ):
            cache_clear = getattr(cached_fn, "cache_clear", None)
            if callable(cache_clear):
                cache_clear()
    if not _binary_contract_passes():
        raise RuntimeError("Installed asyncua cannot round-trip IJT AllowSubtypes fields.")


def verify_asyncua_version_compatibility() -> str:
    """Require the Performance Client's declared minimum asyncua release and binary contract."""
    import asyncua

    version = str(getattr(asyncua, "__version__", "unknown"))
    try:
        parsed = Version(version)
    except InvalidVersion as exc:
        raise RuntimeError(f"asyncua {version} is unsupported. Install asyncua>=2.2.0.") from exc
    if parsed < Version("2.2.0"):
        raise RuntimeError(f"asyncua {version} is unsupported. Install asyncua>=2.2.0.")
    _ensure_allow_subtypes_contract()
    return version


def apply_session_policy(client: Client, session_timeout_ms: int = DEFAULT_REQUESTED_SESSION_TIMEOUT_MS) -> Client:
    """Configures safe session, request, and watchdog timeouts on a client before connecting.

    asyncua 2.x accepts ``timeout`` / ``watchdog_intervall`` on the constructor, then keeps them
    as ``uaclient._timeout`` and ``_watchdog_intervall``. Assigning public ``.timeout`` attributes
    does not update those live fields, so this sets the real storage (and mirrors the constructor
    names for test doubles).
    """
    verify_asyncua_version_compatibility()
    target = getattr(client, "aio_obj", client)
    target.session_timeout = session_timeout_ms
    client.session_timeout = session_timeout_ms

    ua_client = getattr(target, "uaclient", None)
    if ua_client is not None:
        setattr(ua_client, "_timeout", DEFAULT_CLIENT_TIMEOUT_S)
    setattr(target, "_watchdog_intervall", DEFAULT_WATCHDOG_INTERVAL_S)
    # Test doubles and wrappers may only expose the constructor parameter names.
    setattr(client, "timeout", DEFAULT_CLIENT_TIMEOUT_S)
    setattr(client, "watchdog_intervall", DEFAULT_WATCHDOG_INTERVAL_S)

    return client


def open_client(url: str, *, client_cls: Any = None) -> Client:
    """Open one asyncua client with the load-test timeouts applied before connect.

    ``client_cls`` lets a caller pass its own Client symbol (tests patch that symbol).
    A double that only accepts the URL still receives the timeouts through ``apply_session_policy``.
    """
    factory = Client if client_cls is None else client_cls
    try:
        client = factory(
            url,
            timeout=DEFAULT_CLIENT_TIMEOUT_S,
            watchdog_intervall=DEFAULT_WATCHDOG_INTERVAL_S,
        )
    except TypeError:
        client = factory(url)
    return apply_session_policy(client)


async def load_ijt_type_definitions(client: Client) -> None:
    """Tells the OPC UA client to read the server's data dictionary so custom structures unpack into Python objects."""
    res = client.load_data_type_definitions()
    if asyncio.iscoroutine(res):
        await res


async def is_client_connected(client: Client | None) -> bool:
    """Checks whether the client is actively connected and its session is open."""
    if client is None:
        return False
    try:
        target = getattr(client, "aio_obj", client)
        ua_client = getattr(target, "uaclient", None)
        if ua_client is None:
            return False

        has_session = getattr(ua_client, "has_session", None)
        client_state = getattr(ua_client, "state", None)
        if has_session is not None or client_state is not None:
            state_value = getattr(client_state, "value", client_state)
            return bool(has_session) and str(state_value).strip().lower() == "connected"

        protocol = getattr(ua_client, "protocol", None)
        socket_state = getattr(protocol, "state", None)
        state_value = getattr(socket_state, "value", socket_state)
        return str(state_value).strip().lower() == "open"
    except Exception:
        return False


async def disconnect_client(client: Client | None, settle_delay: float = DISCONNECT_SETTLE_DELAY_S) -> None:
    """Disconnects an OPC UA client and pauses briefly to let the server release the session,
    reducing the risk of 'BadTooManySessions' during rapid reconnect loops.
    """
    if client is None:
        return
    try:
        res = client.disconnect()
        if asyncio.iscoroutine(res):
            await res
    except Exception as exc:
        logger.debug(f"Client disconnect cleanup notice: {exc}")
    finally:
        if settle_delay > 0:
            await asyncio.sleep(settle_delay)
