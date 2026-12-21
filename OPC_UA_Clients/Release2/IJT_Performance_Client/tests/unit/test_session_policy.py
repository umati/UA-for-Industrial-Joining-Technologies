"""
Unit tests for session policy, timeout configuration,
connection guards, and native asyncua binary contract verification.
"""

from dataclasses import dataclass, field
from typing import Annotated
from unittest.mock import AsyncMock, MagicMock

import pytest
from asyncua import ua
from asyncua.ua import ua_binary, uatypes

from src.engine import session_policy
from src.engine.session_policy import (
    apply_session_policy,
    disconnect_client,
    is_client_connected,
    load_ijt_type_definitions,
    verify_asyncua_version_compatibility,
)


def test_apply_session_policy():
    mock_client = MagicMock()
    mock_client.aio_obj = MagicMock()

    result = apply_session_policy(mock_client, 120_000)
    assert result is mock_client
    assert mock_client.session_timeout == 120_000
    assert mock_client.aio_obj.session_timeout == 120_000


@pytest.mark.asyncio
async def test_load_ijt_type_definitions_coroutine():
    mock_client = MagicMock()
    mock_client.load_data_type_definitions = AsyncMock()
    await load_ijt_type_definitions(mock_client)
    mock_client.load_data_type_definitions.assert_awaited_once()


@pytest.mark.asyncio
async def test_load_ijt_type_definitions_sync():
    mock_client = MagicMock()
    mock_client.load_data_type_definitions = MagicMock(return_value=None)
    await load_ijt_type_definitions(mock_client)
    mock_client.load_data_type_definitions.assert_called_once()


@pytest.mark.asyncio
async def test_is_client_connected_states():
    assert await is_client_connected(None) is False

    mock_client = MagicMock()
    mock_client.aio_obj = mock_client
    mock_client.uaclient = None
    assert await is_client_connected(mock_client) is False

    mock_ua = MagicMock()
    mock_ua.has_session = True
    mock_ua.state = "connected"
    mock_client.uaclient = mock_ua
    assert await is_client_connected(mock_client) is True

    mock_ua.state = "disconnected"
    assert await is_client_connected(mock_client) is False

    del mock_ua.has_session
    del mock_ua.state
    mock_protocol = MagicMock()
    mock_protocol.state = "open"
    mock_ua.protocol = mock_protocol
    assert await is_client_connected(mock_client) is True

    mock_protocol.state = "closed"
    assert await is_client_connected(mock_client) is False


@pytest.mark.asyncio
async def test_disconnect_client_clean():
    await disconnect_client(None, settle_delay=0)

    mock_client = MagicMock()
    mock_client.disconnect = AsyncMock()
    await disconnect_client(mock_client, settle_delay=0.01)
    mock_client.disconnect.assert_awaited_once()

    mock_client_err = MagicMock()
    mock_client_err.disconnect = AsyncMock(side_effect=RuntimeError("Socket already closed"))
    await disconnect_client(mock_client_err, settle_delay=0)


@pytest.mark.asyncio
async def test_is_client_connected_exception():
    mock_bad_client = MagicMock()
    type(mock_bad_client).aio_obj = property(fget=MagicMock(side_effect=RuntimeError("Corrupt state")))
    assert await is_client_connected(mock_bad_client) is False


def test_native_asyncua_number_field_round_trips_without_monkey_patch():
    @dataclass
    class DummyTrace:
        Value: Annotated[uatypes.Number, "AllowSubtypes"] = field(
            default_factory=lambda: ua.Variant(12.34, ua.VariantType.Double)
        )

    encoded = ua_binary.to_binary(DummyTrace, DummyTrace())
    decoded = ua_binary.from_binary(DummyTrace, ua_binary.Buffer(encoded))
    assert isinstance(decoded, DummyTrace)
    assert isinstance(decoded.Value, ua.Variant)
    assert decoded.Value.Value == 12.34


def test_verify_asyncua_version_compatibility_accepts_newer_release(monkeypatch):
    import asyncua

    monkeypatch.setattr(asyncua, "__version__", "3.0.0")
    assert verify_asyncua_version_compatibility() == "3.0.0"


def test_standalone_verifier_rejects_unsupported_release(monkeypatch):
    import asyncua

    monkeypatch.setattr(asyncua, "__version__", "2.2.0")
    assert verify_asyncua_version_compatibility() == "2.2.0"

    monkeypatch.setattr(asyncua, "__version__", "2.1.0")
    with pytest.raises(RuntimeError, match="Install asyncua>=2.2.0"):
        verify_asyncua_version_compatibility()


@pytest.mark.parametrize("version", ["2.2.0.dev1", "2.2.0rc1"])
def test_standalone_verifier_rejects_prerelease_below_floor(monkeypatch, version):
    import asyncua

    monkeypatch.setattr(asyncua, "__version__", version)

    with pytest.raises(RuntimeError, match="Install asyncua>=2.2.0"):
        verify_asyncua_version_compatibility()


def test_apply_session_policy_verifies_native_contract(monkeypatch):
    verify = MagicMock(return_value="2.2.0")
    monkeypatch.setattr(session_policy, "verify_asyncua_version_compatibility", verify)

    session_policy.apply_session_policy(MagicMock())

    verify.assert_called_once_with()
