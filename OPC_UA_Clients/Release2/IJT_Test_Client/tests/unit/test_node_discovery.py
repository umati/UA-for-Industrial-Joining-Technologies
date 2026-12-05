"""
Unit tests for helpers/node_discovery.py

Tests the pure-Python utility functions that do not require a live OPC UA server:
  - _ref_type_nodeid: creates a namespace-0 NodeId from an integer id
  - _node_from_ref: wraps a NodeId in a Node bound to the same session
"""

import itertools
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from asyncua import ua
from asyncua.common.node import Node as UANode

from helpers import node_discovery
from helpers.namespaces import NS_IJT_BASE, NS_OPC_UA, IJTTypes, RefTypes
from helpers.node_discovery import _browse_refs, _node_from_ref, _ref_type_nodeid

_FAKE_NODE_IDS = itertools.count(1)


class FakeNode:
    def __init__(self, refs=None, refs_by_type=None, value=None, exc=None):
        self.session = MagicMock()
        self.nodeid = ua.NodeId(next(_FAKE_NODE_IDS), 2)
        self.refs = refs or []
        self.refs_by_type = refs_by_type or {}
        self.value = value
        self.exc = exc
        self.reference_calls = []

    async def get_references(self, **kwargs):
        self.reference_calls.append(kwargs)
        if self.exc is not None:
            raise self.exc
        ref_key = kwargs.get("refs")
        if isinstance(ref_key, ua.NodeId):
            ref_key = ref_key.Identifier
        return self.refs_by_type.get(ref_key, self.refs)

    async def read_value(self):
        if self.exc is not None:
            raise self.exc
        return self.value


class FakeClient:
    def __init__(self, objects_node, namespaces=None):
        self.objects_node = objects_node
        self.namespaces = namespaces or {
            NS_OPC_UA: 0,
            NS_IJT_BASE: 2,
        }

    async def get_namespace_index(self, uri):
        return self.namespaces[uri]

    def get_objects_node(self):
        return self.objects_node


def ref(name, ns=2, node_id=100, type_id=None, node_class=ua.NodeClass.Object):
    return SimpleNamespace(
        BrowseName=ua.QualifiedName(name, ns),
        NodeId=ua.NodeId(node_id, ns),
        TypeDefinition=ua.NodeId(type_id or 0, ns),
        NodeClass=node_class,
    )


@pytest.mark.asyncio
async def test_piu_absence_inventory_covers_other_joining_systems_and_variable_children(monkeypatch):
    objects = FakeNode(refs=[ref("FirstSystem", node_id=1), ref("SecondSystem", node_id=2)])
    first = FakeNode(refs=[ref("ProductInstanceUri", node_id=3, node_class=ua.NodeClass.Variable)])
    second = FakeNode(refs=[ref("Identification", node_id=4, node_class=ua.NodeClass.Variable)])
    identification = FakeNode(refs=[ref("ProductInstanceUri", node_id=5, node_class=ua.NodeClass.Variable)])
    nodes = {
        1: first,
        2: second,
        3: FakeNode(value="urn:first-tool"),
        4: identification,
        5: FakeNode(value="urn:second-tool"),
    }
    monkeypatch.setattr(node_discovery, "_node_from_ref", lambda _node, node_id: nodes[node_id.Identifier])
    assert await node_discovery.read_exposed_product_instance_uris(FakeClient(objects), 2) == frozenset(
        {"urn:first-tool", "urn:second-tool"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["cycle", "invalid_value", "remote", "deadline"])
async def test_piu_inventory_refuses_incomplete_exposure_and_handles_cycles(monkeypatch, problem):
    objects = FakeNode()
    child_ref = ref("ProductInstanceUri", node_id=1, node_class=ua.NodeClass.Variable)
    child = FakeNode(value="" if problem == "invalid_value" else "urn:tool")
    objects.refs = [child_ref]
    if problem == "remote":
        child_ref.NodeId = ua.ExpandedNodeId(1, 2, ServerIndex=1)
    if problem == "cycle":
        child.refs = [ref("Objects", node_id=2)]
    monkeypatch.setattr(
        node_discovery, "_node_from_ref", lambda _node, node_id: objects if node_id.Identifier == 2 else child
    )
    if problem == "deadline":
        fake_loop = SimpleNamespace(time=MagicMock(side_effect=[0, 61]))
        monkeypatch.setattr(node_discovery.asyncio, "get_running_loop", lambda: fake_loop)
    if problem == "cycle":
        assert await node_discovery.read_exposed_product_instance_uris(FakeClient(objects), 2) == frozenset(
            {"urn:tool"}
        )
    else:
        with pytest.raises(node_discovery.ProductInstanceUriExposureUnavailable):
            await node_discovery.read_exposed_product_instance_uris(FakeClient(objects), 2)


def test_fake_node_assigns_unique_deterministic_node_ids():
    nodes = [FakeNode() for _ in range(1000)]
    node_ids = {node.nodeid for node in nodes}
    assert len(node_ids) == 1000


class TestRefTypeNodeId:
    def test_returns_nodeid_with_namespace_zero(self):
        node_id = _ref_type_nodeid(33)
        assert node_id.NamespaceIndex == 0

    def test_returns_nodeid_with_correct_identifier(self):
        node_id = _ref_type_nodeid(33)
        assert node_id.Identifier == 33

    def test_different_ids_produce_different_nodeids(self):
        a = _ref_type_nodeid(33)
        b = _ref_type_nodeid(45)
        assert a.Identifier != b.Identifier

    def test_returns_ua_nodeid_type(self):
        node_id = _ref_type_nodeid(33)
        assert isinstance(node_id, ua.NodeId)

    def test_hierarchical_references_id(self):
        node_id = _ref_type_nodeid(33)
        assert node_id.Identifier == 33

    def test_organizes_id(self):
        node_id = _ref_type_nodeid(35)
        assert node_id.Identifier == 35
        assert node_id.NamespaceIndex == 0


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionError("client is disconnected"),
        TimeoutError("browse timed out"),
        ua.UaStatusCodeError(ua.StatusCodes.BadSessionClosed),
        ua.UaStatusCodeError(ua.StatusCodes.BadConnectionClosed),
    ],
)
@pytest.mark.parametrize(
    "lookup",
    [
        lambda node: node_discovery.find_joining_system(FakeClient(node)),
        lambda node: node_discovery.find_child_by_browse_name(node, "Results", 2),
        lambda node: node_discovery.find_child_by_browse_name_any(node, "Results", [2, 3]),
        lambda node: node_discovery.browse_folder_instances(node),
        lambda node: node_discovery.get_type_definition(node),
        lambda node: node_discovery.get_interface_types(node),
        lambda node: node_discovery.get_associated_assets(node),
        lambda node: node_discovery.get_children_by_reference(node, RefTypes.HAS_COMPONENT),
        lambda node: node_discovery.find_child_by_reference_type(node, "Results", 2, RefTypes.HAS_COMPONENT),
    ],
)
async def test_discovery_preserves_communication_failure(exc, lookup):
    with pytest.raises(type(exc)) as caught:
        await lookup(FakeNode(exc=exc))
    assert caught.value is exc


def test_optional_discovery_errors_are_logged(caplog):
    node_discovery._handle_discovery_error(RuntimeError("unsupported lookup"))
    assert "unsupported lookup" in caplog.text


@pytest.mark.parametrize(
    "lookup",
    [
        lambda client: node_discovery.read_tool_product_instance_uri(client, 2, 3),
        lambda client: node_discovery.read_tool_enabled(client, 2, 3, "urn:tool:1"),
    ],
)
async def test_tool_discovery_preserves_communication_failure(monkeypatch, lookup):
    exc = ConnectionError("client is disconnected")
    monkeypatch.setattr(node_discovery, "find_joining_system", AsyncMock(side_effect=exc))
    with pytest.raises(ConnectionError) as caught:
        await lookup(object())
    assert caught.value is exc


class TestNodeFromRef:
    def test_returns_uanode_instance(self):
        mock_session = MagicMock()
        source = UANode(mock_session, ua.NodeId(1, 0))
        node_id = ua.NodeId(42, 3)
        result = _node_from_ref(source, node_id)
        assert isinstance(result, UANode)

    def test_uses_same_session_as_source(self):
        mock_session = MagicMock()
        source = UANode(mock_session, ua.NodeId(1, 0))
        result = _node_from_ref(source, ua.NodeId(99, 2))
        assert result.session is mock_session

    def test_uses_provided_nodeid(self):
        mock_session = MagicMock()
        source = UANode(mock_session, ua.NodeId(1, 0))
        target_id = ua.NodeId(77, 5)
        result = _node_from_ref(source, target_id)
        assert result.nodeid == target_id


@pytest.mark.asyncio
async def test_browse_refs_uses_hierarchical_references_and_timeout():
    node = FakeNode(refs=[ref("Child", node_id=1)])

    refs = await _browse_refs(node, timeout=0.1)

    assert refs[0].BrowseName.Name == "Child"
    assert node.reference_calls[0]["refs"] == 33
    assert node.reference_calls[0]["direction"] == ua.BrowseDirection.Forward
    assert node.reference_calls[0]["includesubtypes"] is True


@pytest.mark.asyncio
async def test_find_child_by_browse_name_matches_name_and_namespace():
    parent = FakeNode(refs=[ref("Other", ns=3, node_id=1), ref("Target", ns=4, node_id=2)])

    result = await node_discovery.find_child_by_browse_name(parent, "Target", 4)

    assert result is not None
    assert result.nodeid == ua.NodeId(2, 4)


@pytest.mark.asyncio
async def test_find_child_by_browse_name_returns_none_on_error_or_no_match():
    assert await node_discovery.find_child_by_browse_name(FakeNode(exc=RuntimeError("boom")), "X", 2) is None
    assert await node_discovery.find_child_by_browse_name(FakeNode(refs=[]), "X", 2) is None


@pytest.mark.asyncio
async def test_find_child_by_browse_name_any_skips_none_and_duplicate_namespaces(monkeypatch):
    calls = []

    async def fake_find(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        calls.append(ns_index)
        return "node" if ns_index == 4 else None

    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find)

    result = await node_discovery.find_child_by_browse_name_any(object(), "MethodSet", [None, 3, 3, 4])

    assert result == "node"
    assert calls == [3, 4]


@pytest.mark.asyncio
async def test_find_child_by_browse_name_any_returns_none_when_all_fail(monkeypatch):
    """Test that find_child_by_browse_name_any returns None when no namespace has the child."""

    async def fake_find(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        return None

    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find)

    result = await node_discovery.find_child_by_browse_name_any(object(), "MethodSet", [3, 4, 5])

    assert result is None


@pytest.mark.asyncio
async def test_browse_folder_instances_formats_browse_names_and_handles_errors():
    folder = FakeNode(refs=[ref("ToolA", ns=7, node_id=42)])

    results = await node_discovery.browse_folder_instances(folder)

    assert results[0][0] == "7:ToolA"
    assert results[0][1].nodeid == ua.NodeId(42, 7)
    assert await node_discovery.browse_folder_instances(FakeNode(exc=RuntimeError("boom"))) == []


@pytest.mark.asyncio
async def test_get_type_definition_returns_first_type_or_none():
    node = FakeNode(refs_by_type={RefTypes.HAS_TYPE_DEFINITION: [ref("Type", node_id=IJTTypes.JOINING_SYSTEM_TYPE)]})

    assert await node_discovery.get_type_definition(node) == ua.NodeId(IJTTypes.JOINING_SYSTEM_TYPE, 2)
    assert await node_discovery.get_type_definition(FakeNode(exc=RuntimeError("boom"))) is None


@pytest.mark.asyncio
async def test_interface_and_associated_asset_helpers():
    iface = ref("IJoiningSystem", node_id=1234)
    asset = ref("ToolA", node_id=22)
    node = FakeNode(
        refs_by_type={
            RefTypes.HAS_INTERFACE: [iface],
            RefTypes.ASSOCIATED_WITH: [asset],
            RefTypes.HAS_ADD_IN: [ref("AddIn", node_id=33)],
        }
    )

    assert await node_discovery.get_interface_types(node) == [ua.NodeId(1234, 2)]
    assert await node_discovery.has_interface(node, 2, 1234) is True
    assert await node_discovery.has_interface(node, 2, 9999) is False
    assert (await node_discovery.get_associated_assets(node))[0].nodeid == ua.NodeId(22, 2)
    assert (await node_discovery.get_add_in_nodes(node))[0].nodeid == ua.NodeId(33, 2)
    assert await node_discovery.get_interface_types(FakeNode(exc=RuntimeError("boom"))) == []


@pytest.mark.asyncio
async def test_get_associated_assets_handles_exception():
    """Test that get_associated_assets returns empty list on exception."""
    node = FakeNode(exc=RuntimeError("get_references failed"))

    result = await node_discovery.get_associated_assets(node)

    assert result == []


@pytest.mark.asyncio
async def test_get_children_by_reference_and_find_child_by_reference_type():
    parent = FakeNode(refs_by_type={RefTypes.HAS_COMPONENT: [ref("PhysicalQuantity", ns=7, node_id=44)]})

    children = await node_discovery.get_children_by_reference(parent, RefTypes.HAS_COMPONENT)
    match = await node_discovery.find_child_by_reference_type(
        parent,
        "PhysicalQuantity",
        7,
        RefTypes.HAS_COMPONENT,
    )

    assert children[0].nodeid == ua.NodeId(44, 7)
    assert match is not None
    assert match.nodeid == ua.NodeId(44, 7)
    assert await node_discovery.find_child_by_reference_type(parent, "Missing", 7, RefTypes.HAS_COMPONENT) is None
    assert await node_discovery.get_children_by_reference(FakeNode(exc=RuntimeError("boom")), 1) == []


@pytest.mark.asyncio
async def test_find_method_node_delegates_to_browse_name_lookup(monkeypatch):
    async def fake_find(parent, browse_name, ns_index):
        assert browse_name == "GetLatestResult"
        assert ns_index == 2
        return "method-node"

    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find)

    assert await node_discovery.find_method_node(object(), "GetLatestResult", 2) == "method-node"


@pytest.mark.asyncio
async def test_find_method_set_tries_di_ijt_and_app_namespaces(monkeypatch):
    calls = []

    async def fake_find(parent, browse_name, ns_index):
        calls.append(ns_index)
        return "method-set" if ns_index == 8 else None

    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find)

    result = await node_discovery.find_method_set(object(), ns_di=5, ns_ijt=7, ns_app=8)

    assert result == "method-set"
    assert calls == [5, 7, 8]


@pytest.mark.asyncio
async def test_read_tool_enabled_finds_matching_tool_and_boolean(monkeypatch):
    nodes: dict[str, Any] = {
        "joining": object(),
        "asset_management": object(),
        "assets": object(),
        "tools": object(),
        "tool": object(),
        "identification": object(),
        "piu": AsyncMock(),
        "parameters": object(),
        "enabled": AsyncMock(),
    }
    nodes["piu"].read_value.return_value = "urn:tool:1"
    nodes["enabled"].read_value.return_value = True

    async def find_child(parent, name, _namespaces):
        mapping = {
            (nodes["joining"], "AssetManagement"): nodes["asset_management"],
            (nodes["asset_management"], "Assets"): nodes["assets"],
            (nodes["assets"], "Tools"): nodes["tools"],
            (nodes["tool"], "Identification"): nodes["identification"],
            (nodes["identification"], "ProductInstanceUri"): nodes["piu"],
            (nodes["tool"], "Parameters"): nodes["parameters"],
            (nodes["parameters"], "Enabled"): nodes["enabled"],
        }
        return mapping.get((parent, name))

    monkeypatch.setattr(node_discovery, "find_joining_system", AsyncMock(return_value=nodes["joining"]))
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name_any", find_child)
    monkeypatch.setattr(
        node_discovery,
        "browse_folder_instances",
        AsyncMock(return_value=[("Tool1", nodes["tool"])]),
    )

    enabled = await node_discovery.read_tool_enabled(object(), 7, 5, "urn:tool:1", 2)

    assert enabled is True


@pytest.mark.asyncio
async def test_read_tool_enabled_returns_none_for_non_boolean_value(monkeypatch):
    piu = AsyncMock()
    piu.read_value.return_value = "urn:tool:1"
    enabled = AsyncMock()
    enabled.read_value.return_value = "true"
    children = iter([object(), object(), object(), object(), piu, object(), enabled])

    monkeypatch.setattr(node_discovery, "find_joining_system", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        node_discovery,
        "find_child_by_browse_name_any",
        AsyncMock(side_effect=lambda *_args: next(children)),
    )
    monkeypatch.setattr(
        node_discovery,
        "browse_folder_instances",
        AsyncMock(return_value=[("Tool1", object())]),
    )

    assert await node_discovery.read_tool_enabled(object(), 7, 5, "urn:tool:1") is None


@pytest.mark.asyncio
async def test_read_tool_enabled_none_branches(monkeypatch):
    # 1. find_joining_system is None
    monkeypatch.setattr(node_discovery, "find_joining_system", AsyncMock(return_value=None))
    assert await node_discovery.read_tool_enabled(object(), 7, 5, "urn:tool:1") is None

    # 2. asset_management is None
    monkeypatch.setattr(node_discovery, "find_joining_system", AsyncMock(return_value=object()))
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name_any", AsyncMock(return_value=None))
    assert await node_discovery.read_tool_enabled(object(), 7, 5, "urn:tool:1") is None

    # 3. assets is None
    call_count = 0

    async def _mock_find_assets(*_a):
        nonlocal call_count
        call_count += 1
        return object() if call_count == 1 else None

    monkeypatch.setattr(node_discovery, "find_child_by_browse_name_any", AsyncMock(side_effect=_mock_find_assets))
    assert await node_discovery.read_tool_enabled(object(), 7, 5, "urn:tool:1") is None

    # 4. tools is None
    call_count = 0

    async def _mock_find_tools(*_a):
        nonlocal call_count
        call_count += 1
        return object() if call_count <= 2 else None

    monkeypatch.setattr(node_discovery, "find_child_by_browse_name_any", AsyncMock(side_effect=_mock_find_tools))
    assert await node_discovery.read_tool_enabled(object(), 7, 5, "urn:tool:1") is None

    # 5. tool loops with missing identification, missing piu_node, unmatched piu, missing parameters, missing enabled_node
    # Tool 1: missing identification
    # Tool 2: missing piu_node
    # Tool 3: unmatched piu ("urn:other")
    # Tool 4: missing parameters
    # Tool 5: missing enabled_node
    t1, t2, t3, t4, t5 = object(), object(), object(), object(), object()
    monkeypatch.setattr(
        node_discovery,
        "browse_folder_instances",
        AsyncMock(return_value=[("T1", t1), ("T2", t2), ("T3", t3), ("T4", t4), ("T5", t5)]),
    )

    piu3 = AsyncMock()
    piu3.read_value.return_value = "urn:other"
    piu4 = AsyncMock()
    piu4.read_value.return_value = "urn:tool:1"

    step = 0

    async def _mock_complex_tree(_parent, name, *_a):
        nonlocal step
        if name in ("AssetManagement", "Assets", "Tools"):
            return object()
        if _parent is t1 and name == "Identification":
            return None
        if _parent is t2 and name == "Identification":
            return object()
        if _parent is not t1 and _parent is not t2 and name == "Identification":
            return object()
        if name == "ProductInstanceUri":
            step += 1
            if step == 1:  # t2
                return None
            if step == 2:  # t3
                return piu3
            return piu4  # t4
        if name == "Parameters":
            return None  # t4 missing parameters
        return None

    monkeypatch.setattr(node_discovery, "find_child_by_browse_name_any", AsyncMock(side_effect=_mock_complex_tree))
    assert await node_discovery.read_tool_enabled(object(), 7, 5, "urn:tool:1") is None

    # 6. parameters found but enabled node missing
    async def _mock_missing_enabled(_parent, name, *_a):
        if name in ("AssetManagement", "Assets", "Tools", "Identification"):
            return object()
        if name == "ProductInstanceUri":
            p = AsyncMock()
            p.read_value.return_value = "urn:tool:1"
            return p
        if name == "Parameters":
            return object()
        if name == "Enabled":
            return None
        return None

    monkeypatch.setattr(node_discovery, "browse_folder_instances", AsyncMock(return_value=[("Tool", object())]))
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name_any", AsyncMock(side_effect=_mock_missing_enabled))
    assert await node_discovery.read_tool_enabled(object(), 7, 5, "urn:tool:1") is None

    # 7. Exception in browse_folder_instances or reading
    monkeypatch.setattr(node_discovery, "browse_folder_instances", AsyncMock(side_effect=RuntimeError("Browse failed")))
    assert await node_discovery.read_tool_enabled(object(), 7, 5, "urn:tool:1") is None


@pytest.mark.asyncio
async def test_find_joining_system_checks_top_level_then_one_level_deeper(monkeypatch):
    objects = FakeNode()
    top = FakeNode()
    nested = FakeNode()
    child_ref = ref("Folder", node_id=1)
    nested_ref = ref("JoiningSystem", node_id=2)

    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        if node is objects:
            return [child_ref]
        if node is top:
            return [nested_ref]
        return []

    def fake_node_from_ref(source, node_id):
        return top if node_id == child_ref.NodeId else nested

    async def fake_type_definition(node, ns_opc_ua=0):
        return ua.NodeId(IJTTypes.JOINING_SYSTEM_TYPE, 2) if node is nested else None

    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)
    monkeypatch.setattr(node_discovery, "_node_from_ref", fake_node_from_ref)
    monkeypatch.setattr(node_discovery, "get_type_definition", fake_type_definition)

    result = await node_discovery.find_joining_system(FakeClient(objects))

    assert result is nested


@pytest.mark.asyncio
async def test_find_joining_system_returns_none_when_objects_browse_fails(monkeypatch):
    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        raise RuntimeError("browse failed")

    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)

    assert await node_discovery.find_joining_system(FakeClient(FakeNode())) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requested,second_piu,catalog,binding,policy,expected",
    [
        (None, "TOOL-PIU-2", "single", None, None, "TOOL-PIU-1"),
        (None, "TOOL-PIU-2", "multiple", None, None, "TOOL-PIU-1"),
        (None, None, "multiple", None, None, "TOOL-PIU-1"),
        (None, "TOOL-PIU-2", "multiple", None, "discover_unique", ""),
        (None, None, "multiple", None, "discover_unique", ""),
        (None, "TOOL-PIU-2", "single", None, "exact_match", ""),
        (None, "TOOL-PIU-2", "property", None, None, "TOOL-PIU-1"),
        (None, "TOOL-PIU-2", "duplicate", None, None, "TOOL-PIU-1"),
        ("TOOL-PIU-2", "TOOL-PIU-2", "multiple", None, None, "TOOL-PIU-2"),
        ("missing", "TOOL-PIU-2", "multiple", None, None, ""),
        ("TOOL-PIU-1", "TOOL-PIU-1", "multiple", None, None, ""),
        (None, "TOOL-PIU-1", "multiple", None, None, ""),
        (None, "TOOL-PIU-2", "multiple", "TOOL-PIU-2", None, "TOOL-PIU-2"),
        ("TOOL-PIU-1", "TOOL-PIU-2", "multiple", "TOOL-PIU-2", None, "TOOL-PIU-1"),
    ],
)
async def test_read_tool_product_instance_uri_follows_dynamic_tool_path(
    monkeypatch, caplog, requested, second_piu, catalog, binding, policy, expected
):
    monkeypatch.delenv("OPCUA_TARGET_SERVER_PROFILE", raising=False)
    monkeypatch.delenv("OPCUA_TOOL_SELECTION_POLICY", raising=False)
    if binding is not None:
        monkeypatch.setenv("OPCUA_TARGET_SERVER_PROFILE", "reviewed-controller.yaml")
        monkeypatch.setenv("OPCUA_TOOL_PRODUCT_INSTANCE_URI", binding)
    js = object()
    am = object()
    assets = object()
    tools = object()
    tool = object()
    second_tool = object()
    ident = object()
    second_ident = object()
    pi_node = FakeNode(value="TOOL-PIU-1")
    second_pi_node = FakeNode(value=second_piu)
    tool_ref = ref("ToolA", node_id=101)
    second_ref = ref("ToolB", node_id=102)

    async def fake_find_joining_system(client):
        return js

    async def fake_find_child(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        mapping = {
            (js, "AssetManagement"): am,
            (am, "Assets"): assets,
            (assets, "Tools"): tools,
            (tool, "Identification"): ident,
            (second_tool, "Identification"): second_ident,
            (ident, "ProductInstanceUri"): pi_node if ns_index == 5 else None,
            (second_ident, "ProductInstanceUri"): second_pi_node if ns_index == 5 else None,
        }
        return mapping.get((parent, name))

    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        if node is not tools:
            return []
        return {
            "single": [tool_ref],
            "multiple": [tool_ref, second_ref],
            "property": [ref("ToolCount", node_id=103, node_class=ua.NodeClass.Variable), tool_ref],
            "duplicate": [tool_ref, tool_ref],
        }[catalog]

    def fake_node_from_ref(source, node_id):
        assert source is tools
        return tool if node_id == tool_ref.NodeId else second_tool

    monkeypatch.setattr(node_discovery, "find_joining_system", fake_find_joining_system)
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find_child)
    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)
    monkeypatch.setattr(node_discovery, "_node_from_ref", fake_node_from_ref)

    result = await node_discovery.read_tool_product_instance_uri(
        object(), ns_ijt=7, ns_di=5, expected_tool_uri=requested, policy=policy
    )

    assert result == expected
    if requested is None and binding is None and catalog == "multiple" and policy == "discover_unique":
        assert "requires exactly one Tool, found 2" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool1_state,tool2_state,tool1_procs,tool2_procs,policy,expected",
    [
        ((False, True), (True, True), ["P1"], ["P2"], "first_ready", "TOOL-PIU-2"),
        ((True, False), (True, True), ["P1"], ["P2"], "first_ready", "TOOL-PIU-2"),
        ((True, True), (True, True), [], ["P2"], "first_ready", "TOOL-PIU-2"),
        ((True, True), (True, True), ["P1"], ["P2"], "first_ready", "TOOL-PIU-1"),
        ((False, False), (False, False), ["P1"], ["P2"], "first_ready", ""),
        ((False, False), (True, True), ["P1"], ["P2"], "first_available", "TOOL-PIU-1"),
    ],
)
async def test_read_tool_product_instance_uri_ranks_readiness_and_processes(
    monkeypatch, tool1_state, tool2_state, tool1_procs, tool2_procs, policy, expected
):
    monkeypatch.delenv("OPCUA_TARGET_SERVER_PROFILE", raising=False)
    monkeypatch.delenv("OPCUA_TOOL_SELECTION_POLICY", raising=False)
    js = object()
    am = object()
    assets = object()
    tools = object()
    tool1 = object()
    tool2 = object()
    ident1 = object()
    ident2 = object()
    params1 = object()
    params2 = object()
    pi1 = FakeNode(value="TOOL-PIU-1")
    pi2 = FakeNode(value="TOOL-PIU-2")
    conn1 = FakeNode(value=tool1_state[0])
    en1 = FakeNode(value=tool1_state[1])
    conn2 = FakeNode(value=tool2_state[0])
    en2 = FakeNode(value=tool2_state[1])
    gjpl = FakeNode()
    gjpl.nodeid = ua.NodeId(999, 7)

    class FakeJpm:
        async def call_method(self, _nodeid, piu_variant):
            return [tool1_procs if piu_variant.Value == "TOOL-PIU-1" else tool2_procs]

    jpm = FakeJpm()
    ref1 = ref("ToolA", node_id=101)
    ref2 = ref("ToolB", node_id=102)

    async def fake_find_joining_system(_client):
        return js

    async def fake_find_child(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        mapping = {
            (js, "AssetManagement"): am,
            (js, "JoiningProcessManagement"): jpm if ns_index == 7 else None,
            (jpm, "GetJoiningProcessList"): gjpl if ns_index == 7 else None,
            (am, "Assets"): assets,
            (assets, "Tools"): tools,
            (tool1, "Identification"): ident1,
            (tool2, "Identification"): ident2,
            (ident1, "ProductInstanceUri"): pi1 if ns_index == 5 else None,
            (ident2, "ProductInstanceUri"): pi2 if ns_index == 5 else None,
            (tool1, "Parameters"): params1 if ns_index == 7 else None,
            (tool2, "Parameters"): params2 if ns_index == 7 else None,
            (params1, "Connected"): conn1 if ns_index == 7 else None,
            (params1, "Enabled"): en1 if ns_index == 7 else None,
            (params2, "Connected"): conn2 if ns_index == 7 else None,
            (params2, "Enabled"): en2 if ns_index == 7 else None,
        }
        return mapping.get((parent, name))

    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        return [ref2, ref1] if node is tools else []

    monkeypatch.setattr(node_discovery, "find_joining_system", fake_find_joining_system)
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find_child)
    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)
    monkeypatch.setattr(node_discovery, "_node_from_ref", lambda _src, nid: tool1 if nid == ref1.NodeId else tool2)

    result = await node_discovery.read_tool_product_instance_uri(object(), ns_ijt=7, ns_di=5, policy=policy)
    assert result == expected


@pytest.mark.asyncio
async def test_read_tool_product_instance_uri_returns_empty_on_missing_or_exception(monkeypatch):
    async def missing_joining_system(client):
        return None

    async def failing_joining_system(client):
        raise RuntimeError("not available")

    monkeypatch.setattr(node_discovery, "find_joining_system", missing_joining_system)
    assert await node_discovery.read_tool_product_instance_uri(object(), ns_ijt=7, ns_di=5) == ""

    monkeypatch.setattr(node_discovery, "find_joining_system", failing_joining_system)
    assert await node_discovery.read_tool_product_instance_uri(object(), ns_ijt=7, ns_di=5) == ""


@pytest.mark.asyncio
async def test_find_joining_system_handles_exception_in_nested_browse(monkeypatch):
    """Test that exceptions in nested browse are caught and iteration continues."""
    objects = FakeNode()
    top1 = FakeNode()
    top2 = FakeNode()
    nested = FakeNode()
    ref1 = ref("Folder1", node_id=1)
    ref2 = ref("Folder2", node_id=2)
    nested_ref = ref("JoiningSystem", node_id=3)

    browse_call_count = [0]

    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        browse_call_count[0] += 1
        if node is objects:
            return [ref1, ref2]
        if node is top1:
            raise RuntimeError("browse failed on first child")
        if node is top2:
            return [nested_ref]
        return []

    def fake_node_from_ref(source, node_id):
        if node_id == ref1.NodeId:
            return top1
        if node_id == ref2.NodeId:
            return top2
        return nested

    async def fake_type_definition(node, ns_opc_ua=0):
        return ua.NodeId(IJTTypes.JOINING_SYSTEM_TYPE, 2) if node is nested else None

    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)
    monkeypatch.setattr(node_discovery, "_node_from_ref", fake_node_from_ref)
    monkeypatch.setattr(node_discovery, "get_type_definition", fake_type_definition)

    result = await node_discovery.find_joining_system(FakeClient(objects))

    # Should find nested in top2 despite top1 browse failing
    assert result is nested


@pytest.mark.asyncio
async def test_find_joining_system_returns_none_when_type_not_found(monkeypatch):
    """Test that find_joining_system returns None when no matching type is found."""
    objects = FakeNode()
    top = FakeNode()
    child_ref = ref("NotAJoiningSystem", node_id=1)

    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        if node is objects:
            return [child_ref]
        return []

    def fake_node_from_ref(source, node_id):
        return top

    async def fake_type_definition(node, ns_opc_ua=0):
        # Return wrong type
        return ua.NodeId(9999, 2)

    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)
    monkeypatch.setattr(node_discovery, "_node_from_ref", fake_node_from_ref)
    monkeypatch.setattr(node_discovery, "get_type_definition", fake_type_definition)

    result = await node_discovery.find_joining_system(FakeClient(objects))

    assert result is None


@pytest.mark.asyncio
async def test_find_joining_system_returns_top_level_match(monkeypatch):
    """Test that find_joining_system returns a match at top level."""
    objects = FakeNode()
    top = FakeNode()
    child_ref = ref("JoiningSystem", node_id=1)

    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        if node is objects:
            return [child_ref]
        return []

    def fake_node_from_ref(source, node_id):
        return top

    async def fake_type_definition(node, ns_opc_ua=0):
        # Return matching type
        return ua.NodeId(IJTTypes.JOINING_SYSTEM_TYPE, 2)

    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)
    monkeypatch.setattr(node_discovery, "_node_from_ref", fake_node_from_ref)
    monkeypatch.setattr(node_discovery, "get_type_definition", fake_type_definition)

    result = await node_discovery.find_joining_system(FakeClient(objects))

    assert result is top


@pytest.mark.asyncio
async def test_find_child_by_reference_type_handles_exception(monkeypatch):
    """Test that find_child_by_reference_type returns None on exception."""
    parent = FakeNode(exc=RuntimeError("get_references failed"))

    result = await node_discovery.find_child_by_reference_type(parent, "Test", 2, RefTypes.HAS_COMPONENT)

    assert result is None


@pytest.mark.asyncio
async def test_find_method_set_returns_none_when_all_namespaces_fail(monkeypatch):
    """Test that find_method_set returns None when MethodSet not found in any namespace."""

    async def fake_find(parent, browse_name, ns_index):
        return None

    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find)

    result = await node_discovery.find_method_set(object(), ns_di=5, ns_ijt=7, ns_app=8)

    assert result is None


@pytest.mark.asyncio
async def test_read_tool_product_instance_uri_handles_missing_navigation_nodes(monkeypatch):
    """Test that read_tool_product_instance_uri returns empty string when navigation fails."""
    js = object()
    am = object()
    assets = object()

    async def fake_find_joining_system(client):
        return js

    async def fake_find_child(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        mapping = {
            (js, "AssetManagement"): am,
            (am, "Assets"): assets,
            (assets, "Tools"): None,  # Tools folder not found
        }
        return mapping.get((parent, name))

    monkeypatch.setattr(node_discovery, "find_joining_system", fake_find_joining_system)
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find_child)

    result = await node_discovery.read_tool_product_instance_uri(object(), ns_ijt=7, ns_di=5)

    assert result == ""


@pytest.mark.asyncio
async def test_read_tool_product_instance_uri_handles_missing_asset_management(monkeypatch):
    """Test that read_tool_product_instance_uri returns empty string when AssetManagement is missing."""
    js = object()

    async def fake_find_joining_system(client):
        return js

    async def fake_find_child(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        mapping = {
            (js, "AssetManagement"): None,  # AssetManagement not found
        }
        return mapping.get((parent, name))

    monkeypatch.setattr(node_discovery, "find_joining_system", fake_find_joining_system)
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find_child)

    result = await node_discovery.read_tool_product_instance_uri(object(), ns_ijt=7, ns_di=5)

    assert result == ""


@pytest.mark.asyncio
async def test_read_tool_product_instance_uri_handles_missing_assets(monkeypatch):
    """Test that read_tool_product_instance_uri returns empty string when Assets is missing."""
    js = object()
    am = object()

    async def fake_find_joining_system(client):
        return js

    async def fake_find_child(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        mapping = {
            (js, "AssetManagement"): am,
            (am, "Assets"): None,  # Assets not found
        }
        return mapping.get((parent, name))

    monkeypatch.setattr(node_discovery, "find_joining_system", fake_find_joining_system)
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find_child)

    result = await node_discovery.read_tool_product_instance_uri(object(), ns_ijt=7, ns_di=5)

    assert result == ""


@pytest.mark.asyncio
async def test_read_tool_product_instance_uri_handles_empty_tools_folder(monkeypatch):
    """Test that read_tool_product_instance_uri returns empty string when Tools folder is empty."""
    js = object()
    am = object()
    assets = object()
    tools = object()

    async def fake_find_joining_system(client):
        return js

    async def fake_find_child(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        mapping = {
            (js, "AssetManagement"): am,
            (am, "Assets"): assets,
            (assets, "Tools"): tools,
        }
        return mapping.get((parent, name))

    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        return []  # Empty Tools folder

    monkeypatch.setattr(node_discovery, "find_joining_system", fake_find_joining_system)
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find_child)
    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)

    result = await node_discovery.read_tool_product_instance_uri(object(), ns_ijt=7, ns_di=5)

    assert result == ""


@pytest.mark.asyncio
async def test_read_tool_product_instance_uri_handles_missing_identification(monkeypatch):
    """Test that read_tool_product_instance_uri returns empty when Identification node is missing."""
    js = object()
    am = object()
    assets = object()
    tools = object()
    tool = object()
    tool_ref = ref("ToolA", node_id=101)

    async def fake_find_joining_system(client):
        return js

    async def fake_find_child(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        mapping = {
            (js, "AssetManagement"): am,
            (am, "Assets"): assets,
            (assets, "Tools"): tools,
            (tool, "Identification"): None,  # Identification not found
        }
        return mapping.get((parent, name))

    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        return [tool_ref] if node is tools else []

    def fake_node_from_ref(source, node_id):
        return tool

    monkeypatch.setattr(node_discovery, "find_joining_system", fake_find_joining_system)
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find_child)
    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)
    monkeypatch.setattr(node_discovery, "_node_from_ref", fake_node_from_ref)

    result = await node_discovery.read_tool_product_instance_uri(object(), ns_ijt=7, ns_di=5)

    assert result == ""


@pytest.mark.asyncio
async def test_read_tool_product_instance_uri_handles_missing_product_instance_uri(monkeypatch):
    """Test that read_tool_product_instance_uri returns empty when ProductInstanceUri is missing."""
    js = object()
    am = object()
    assets = object()
    tools = object()
    tool = object()
    ident = object()
    tool_ref = ref("ToolA", node_id=101)

    async def fake_find_joining_system(client):
        return js

    async def fake_find_child(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        mapping = {
            (js, "AssetManagement"): am,
            (am, "Assets"): assets,
            (assets, "Tools"): tools,
            (tool, "Identification"): ident,
            (ident, "ProductInstanceUri"): None,  # ProductInstanceUri not found
        }
        return mapping.get((parent, name))

    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        return [tool_ref] if node is tools else []

    def fake_node_from_ref(source, node_id):
        return tool

    monkeypatch.setattr(node_discovery, "find_joining_system", fake_find_joining_system)
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find_child)
    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)
    monkeypatch.setattr(node_discovery, "_node_from_ref", fake_node_from_ref)

    result = await node_discovery.read_tool_product_instance_uri(object(), ns_ijt=7, ns_di=5, ns_app=8)

    assert result == ""


@pytest.mark.asyncio
async def test_read_tool_product_instance_uri_handles_none_value(monkeypatch):
    """Test that read_tool_product_instance_uri returns empty string when value is None."""
    js = object()
    am = object()
    assets = object()
    tools = object()
    tool = object()
    ident = object()
    pi_node = FakeNode(value=None)  # None value
    tool_ref = ref("ToolA", node_id=101)

    async def fake_find_joining_system(client):
        return js

    async def fake_find_child(parent, name, ns_index, timeout=node_discovery._BROWSE_TIMEOUT):
        mapping = {
            (js, "AssetManagement"): am,
            (am, "Assets"): assets,
            (assets, "Tools"): tools,
            (tool, "Identification"): ident,
            (ident, "ProductInstanceUri"): pi_node,
        }
        return mapping.get((parent, name))

    async def fake_browse(node, timeout=node_discovery._BROWSE_TIMEOUT):
        return [tool_ref] if node is tools else []

    def fake_node_from_ref(source, node_id):
        return tool

    monkeypatch.setattr(node_discovery, "find_joining_system", fake_find_joining_system)
    monkeypatch.setattr(node_discovery, "find_child_by_browse_name", fake_find_child)
    monkeypatch.setattr(node_discovery, "_browse_refs", fake_browse)
    monkeypatch.setattr(node_discovery, "_node_from_ref", fake_node_from_ref)

    result = await node_discovery.read_tool_product_instance_uri(object(), ns_ijt=7, ns_di=5)

    assert result == ""
