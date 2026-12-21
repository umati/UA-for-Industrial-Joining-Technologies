from __future__ import annotations

import asyncio
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Annotated
from unittest.mock import AsyncMock

import pytest
from asyncua import ua
from asyncua.client.ua_client import UaClientState, UASocketState
from asyncua.ua import ua_binary

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from opcua_session_policy import (  # noqa: E402
    connect_client,
    disconnect_client,
    is_client_connected,
    verify_asyncua_compatibility,
)
from opcua_session_policy_loader import load_shared_session_policy  # noqa: E402


def test_policy_entry_point_avoids_src_package_collision() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    web_client_dir = repo_root / "OPC_UA_Clients" / "Release2" / "IJT_Web_Client"
    scripts_dir = repo_root / "scripts"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                f"import sys; sys.path.insert(0, {str(web_client_dir)!r}); "
                "import src.python.ijt_logger as web_logger; "
                "before_src = sys.modules['src']; "
                f"sys.path.insert(0, {str(scripts_dir)!r}); "
                "import opcua_session_policy as policy; "
                "assert sys.modules['src'] is before_src; "
                "policy.verify_asyncua_compatibility()"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_policy_loader_uses_requested_file_despite_module_name_collision(
    monkeypatch,
) -> None:
    fake_policy = ModuleType("opcua_session_policy")
    monkeypatch.setitem(sys.modules, "opcua_session_policy", fake_policy)

    loaded = load_shared_session_policy(__file__)

    assert loaded is not fake_policy
    assert loaded.__file__ == str((_SCRIPTS_DIR / "opcua_session_policy.py").resolve())


@dataclass
class _NumericSubtypeEnvelope:
    Value: Annotated[ua.Number, "AllowSubtypes"] = field(
        default_factory=lambda: ua.Variant(42, ua.VariantType.Int32)
    )


@dataclass
class _StructuredSubtypeEnvelope:
    Value: Annotated[ua.ExtensionObject, "AllowSubtypes"] = field(default_factory=ua.EUInformation)


def test_asyncua_2_connected_session_is_detected() -> None:
    client = SimpleNamespace(
        uaclient=SimpleNamespace(
            has_session=True,
            state=UaClientState.CONNECTED,
        )
    )

    assert is_client_connected(client)


def test_open_socket_without_session_is_not_connected() -> None:
    client = SimpleNamespace(
        uaclient=SimpleNamespace(
            has_session=False,
            state=UaClientState.SOCKET_OPEN,
            protocol=SimpleNamespace(state=UASocketState.OPEN),
        )
    )

    assert not is_client_connected(client)


def test_legacy_enum_socket_state_is_detected_by_value() -> None:
    client = SimpleNamespace(
        uaclient=SimpleNamespace(
            protocol=SimpleNamespace(state=UASocketState.OPEN),
        )
    )

    assert is_client_connected(client)


def test_connect_client_is_idempotent_for_active_session() -> None:
    client = SimpleNamespace(
        uaclient=SimpleNamespace(
            has_session=True,
            state=UaClientState.CONNECTED,
        ),
        connect=AsyncMock(),
        session_timeout=None,
    )

    asyncio.run(connect_client(client))

    client.connect.assert_not_awaited()


def test_disconnect_client_propagates_cleanup_failure() -> None:
    client = SimpleNamespace(disconnect=AsyncMock(side_effect=OSError("socket cleanup failed")))

    with pytest.raises(OSError, match="socket cleanup failed"):
        asyncio.run(disconnect_client(client, settle_delay=0))


def test_asyncua_compatibility_is_behavior_based(monkeypatch) -> None:
    import asyncua

    monkeypatch.setattr(asyncua, "__version__", "99.0.0")
    policy_module = sys.modules[verify_asyncua_compatibility.__module__]
    monkeypatch.setattr(policy_module, "_numeric_subtype_round_trips", lambda: True)
    monkeypatch.setattr(policy_module, "_structured_subtype_round_trips", lambda: True)

    assert verify_asyncua_compatibility() == "99.0.0"


def test_asyncua_compatibility_fails_loudly_on_probe_failure(monkeypatch) -> None:
    policy_module = sys.modules[verify_asyncua_compatibility.__module__]
    monkeypatch.setattr(policy_module, "_numeric_subtype_round_trips", lambda: False)

    with pytest.raises(RuntimeError, match="Install asyncua>=2.2.0"):
        verify_asyncua_compatibility()


def test_asyncua_verification_rechecks_runtime_behavior(monkeypatch) -> None:
    policy_module = sys.modules[verify_asyncua_compatibility.__module__]
    original_numeric = policy_module._numeric_subtype_round_trips
    original_structured = policy_module._structured_subtype_round_trips
    calls = {"numeric": 0, "structured": 0}

    def counted_numeric() -> bool:
        calls["numeric"] += 1
        return original_numeric()

    def counted_structured() -> bool:
        calls["structured"] += 1
        return original_structured()

    monkeypatch.setattr(policy_module, "_numeric_subtype_round_trips", counted_numeric)
    monkeypatch.setattr(policy_module, "_structured_subtype_round_trips", counted_structured)
    verify_asyncua_compatibility()
    assert calls == {"numeric": 1, "structured": 1}

    verify_asyncua_compatibility()
    assert calls == {"numeric": 2, "structured": 2}


def test_numeric_subtype_round_trips_natively_as_variant() -> None:
    encoded = ua_binary.to_binary(_NumericSubtypeEnvelope, _NumericSubtypeEnvelope())
    decoded = ua_binary.from_binary(_NumericSubtypeEnvelope, ua_binary.Buffer(encoded))

    assert isinstance(decoded.Value, ua.Variant)
    assert decoded.Value.VariantType == ua.VariantType.Int32
    assert decoded.Value.Value == 42


def test_structured_subtype_round_trips_natively_as_extension_object() -> None:
    encoded = ua_binary.to_binary(_StructuredSubtypeEnvelope, _StructuredSubtypeEnvelope())
    decoded = ua_binary.from_binary(_StructuredSubtypeEnvelope, ua_binary.Buffer(encoded))

    assert isinstance(decoded.Value, ua.EUInformation)
