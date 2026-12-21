"""Shared OPC UA client session policy for IJT Python clients."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Annotated, Any, get_args, get_origin, get_type_hints

from asyncua import Client
from asyncua.ua import ua_binary, uatypes
from asyncua.ua.uaerrors import UaError

OPCUA_SESSION_TIMEOUT_MS = 600_000
OPCUA_SESSION_RELEASE_SETTLE_SECS = 0.2
_PATCHED_MARKER = "_ijt_allow_subtypes_patched"


@dataclass
class _NumericSubtypeCompatibilityProbe:
    Value: Annotated[uatypes.Number, "AllowSubtypes"] = dataclass_field(
        default_factory=lambda: ua_binary.ua.Variant(42, ua_binary.ua.VariantType.Int32)
    )


def _default_structured_subtype() -> Any:
    return ua_binary.ua.EUInformation(
        NamespaceUri="urn:ijt:compatibility-probe",
        UnitId=42,
        DisplayName=ua_binary.ua.LocalizedText("IJT compatibility"),
        Description=ua_binary.ua.LocalizedText("Structured subtype probe"),
    )


@dataclass
class _StructuredSubtypeCompatibilityProbe:
    Value: Annotated[ua_binary.ua.EUInformation, "AllowSubtypes"] = dataclass_field(
        default_factory=_default_structured_subtype
    )


def _is_annotated_number(uatype: object) -> bool:
    return get_origin(uatype) is Annotated and get_args(uatype)[:1] == (uatypes.Number,)


def apply_session_policy(client: Client) -> Client:
    """Apply the shared IJT OPC UA session policy to *client*."""
    client.session_timeout = OPCUA_SESSION_TIMEOUT_MS
    verify_asyncua_compatibility()
    return client


def is_client_connected(client: Client | None) -> bool:
    """Return whether asyncua has an active session on an open connection.

    asyncua 2.x exposes enum-backed ``UaClient.state`` and ``has_session`` values.
    Comparing ``str(protocol.state)`` with ``"open"`` is incorrect because an open
    socket renders as ``"UASocketState.OPEN"``. Prefer the session-aware 2.x state
    and retain a value-based socket fallback for older supported client shapes.
    """
    if client is None:
        return False

    ua_client = getattr(client, "uaclient", None)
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


def _numeric_subtype_round_trips() -> bool:
    try:
        source = _NumericSubtypeCompatibilityProbe()
        encoded = ua_binary.to_binary(_NumericSubtypeCompatibilityProbe, source)
        decoded = ua_binary.from_binary(
            _NumericSubtypeCompatibilityProbe,
            ua_binary.Buffer(encoded),
        )
        value = decoded.Value
    except (AssertionError, AttributeError, LookupError, TypeError, UaError, ValueError):
        return False
    return (
        isinstance(value, ua_binary.ua.Variant)
        and value.VariantType == ua_binary.ua.VariantType.Int32
        and value.Value == 42
    )


def _structured_subtype_round_trips() -> bool:
    """Verify concrete AllowSubtypes struct fields wrap/unwrap as ExtensionObject."""
    try:
        inner = _default_structured_subtype()
        bare = ua_binary.to_binary(ua_binary.ua.EUInformation, inner)
        source = _StructuredSubtypeCompatibilityProbe(Value=inner)
        encoded = ua_binary.to_binary(_StructuredSubtypeCompatibilityProbe, source)
        if len(encoded) <= len(bare):
            return False
        decoded = ua_binary.from_binary(
            _StructuredSubtypeCompatibilityProbe,
            ua_binary.Buffer(encoded),
        )
        value = decoded.Value
    except (AssertionError, AttributeError, LookupError, TypeError, UaError, ValueError):
        return False
    return (
        isinstance(value, ua_binary.ua.EUInformation)
        and value.NamespaceUri == "urn:ijt:compatibility-probe"
        and value.UnitId == 42
        and value.DisplayName.Text == "IJT compatibility"
        and value.Description.Text == "Structured subtype probe"
    )


def _apply_allow_subtypes_fix() -> None:
    """Preserve Annotated[..., 'AllowSubtypes'] in asyncua's type-hint resolution.

    asyncua 2.2.0 fixes bare ua.Number serialization (#2115), but its
    ``get_safe_type_hints()`` still omits ``include_extras=True``, which strips
    ``AllowSubtypes`` metadata from generated IJT fields such as
    ``ResultDataType.ResultMetaData`` and causes ``NotEnoughData`` when the
    server sends a concrete subtype (``JoiningResultMetaDataType``) wrapped in
    an ExtensionObject. This minimal adapter preserves ``include_extras=True``
    while keeping ``Annotated[ua.Number, 'AllowSubtypes']`` on asyncua 2.2.0's
    native Variant path.
    """
    if getattr(ua_binary.get_safe_type_hints, _PATCHED_MARKER, False):
        return

    orig_allow_subclass = ua_binary.type_allow_subclass
    orig_create_serializer = ua_binary.create_type_serializer
    orig_create_deserializer = ua_binary._create_type_deserializer

    def _patched_get_safe_type_hints(
        cls: type, extra_ns: dict[str, Any] | None = None
    ) -> dict[str, Any]:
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


def verify_asyncua_compatibility() -> str:
    """Verify the installed asyncua satisfies the IJT binary contract."""
    import asyncua

    version = str(getattr(asyncua, "__version__", "unknown"))
    if not (_numeric_subtype_round_trips() and _structured_subtype_round_trips()):
        _apply_allow_subtypes_fix()
        if not (_numeric_subtype_round_trips() and _structured_subtype_round_trips()):
            raise RuntimeError(
                f"asyncua {version} cannot round-trip IJT numeric and structured "
                "subtype fields. Install asyncua>=2.2.0."
            )
    return version


async def load_ijt_type_definitions(client: Client) -> None:
    """Load IJT custom structures using asyncua's modern DataTypeDefinition path."""
    await client.load_data_type_definitions()


async def connect_client(client: Client) -> None:
    """Connect a client after applying the shared session policy."""
    apply_session_policy(client)
    if is_client_connected(client):
        return
    await client.connect()


async def disconnect_client(
    client: Client | None,
    *,
    settle_delay: float = OPCUA_SESSION_RELEASE_SETTLE_SECS,
    on_error: Callable[[Exception], None] | None = None,
) -> None:
    """Disconnect a client and wait briefly for server-side session release."""
    if client is None:
        return
    try:
        await client.disconnect()
    except Exception as exc:
        if on_error is not None:
            on_error(exc)
        else:
            raise
    finally:
        await asyncio.sleep(settle_delay)
