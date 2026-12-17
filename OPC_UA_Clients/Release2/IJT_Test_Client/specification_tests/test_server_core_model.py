"""
OPC UA Server Object core model checks.

These checks cover base OPC UA information that every Joining System Server
exposes through the standard Server Object. They are OPC UA core probes and
are not IJT conformance unit evidence.

References:
- OPC 10000-5 Sec 6.3.1 ServerType: ServerArray, NamespaceArray and the
  ApplicationUri identity rule.
- OPC 10000-5 Sec 6.3.13 NamespaceMetadataType and Sec 6.3.14 NamespacesType.
- OPC 40450-1 Sec 12.2: namespace index 1 is the local Server URI.
"""

import asyncio
import logging

import pytest
from asyncua import ua

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.live, pytest.mark.opcua_core]

_OPC_UA_NAMESPACE_URI = "http://opcfoundation.org/UA/"
_OP_TIMEOUT_S = 15.0

# OPC 10000-5 Table 22: Mandatory Properties of NamespaceMetadataType.
_NAMESPACE_METADATA_MANDATORY_PROPERTIES = (
    "NamespaceUri",
    "NamespaceVersion",
    "NamespacePublicationDate",
    "IsNamespaceSubset",
    "StaticNodeIdTypes",
    "StaticNumericNodeIdRange",
    "StaticStringNodeIdPattern",
)


async def _read_string_array(client, object_id: int, label: str) -> list[str]:
    try:
        value = await asyncio.wait_for(
            client.get_node(ua.NodeId(object_id, 0)).read_value(),
            timeout=_OP_TIMEOUT_S,
        )
    except ua.UaError as exc:
        pytest.fail(f"Cannot read Server.{label}: {exc}")
    assert isinstance(value, list), f"Server.{label} must be a String array, got {type(value).__name__}"
    assert all(isinstance(entry, str) for entry in value), f"Server.{label} must contain only String values"
    return value


async def _namespace_metadata_objects(client) -> list:
    """Return Objects under Server.Namespaces, skipping when the optional component is absent."""
    namespaces = client.get_node(ua.NodeId(ua.ObjectIds.Server_Namespaces, 0))
    try:
        await asyncio.wait_for(namespaces.read_browse_name(), timeout=_OP_TIMEOUT_S)
    except ua.UaStatusCodeError as exc:
        if exc.code != ua.StatusCodes.BadNodeIdUnknown:
            raise
        pytest.skip("Server.Namespaces is Optional in OPC 10000-5 Table 9 and is not exposed by this Server")
    refs = await asyncio.wait_for(
        namespaces.get_references(
            refs=ua.ObjectIds.HasComponent,
            direction=ua.BrowseDirection.Forward,
            includesubtypes=True,
            nodeclassmask=ua.NodeClass.Object,
        ),
        timeout=_OP_TIMEOUT_S,
    )
    children = [client.get_node(ref.NodeId) for ref in refs]
    if not children:
        pytest.skip("Server.Namespaces exposes no NamespaceMetadataType Objects")
    return children


async def _read_metadata_namespace_uri(metadata_node) -> str:
    browse_name = await asyncio.wait_for(metadata_node.read_browse_name(), timeout=_OP_TIMEOUT_S)
    try:
        uri_node = await asyncio.wait_for(
            metadata_node.get_child(ua.QualifiedName("NamespaceUri", 0)),
            timeout=_OP_TIMEOUT_S,
        )
        value = await asyncio.wait_for(uri_node.read_value(), timeout=_OP_TIMEOUT_S)
    except ua.UaError as exc:
        pytest.fail(f"NamespaceMetadata Object {browse_name.to_string()} has no readable NamespaceUri Property: {exc}")
    assert isinstance(value, str) and value, (
        f"NamespaceMetadata Object {browse_name.to_string()} NamespaceUri must be a non-empty String, got {value!r}"
    )
    return value


async def test_server_array_index_0_matches_namespace_array_index_1(session_client):
    """ServerArray[0] and NamespaceArray[1] both identify the local Server.

    OPC 10000-5 Sec 6.3.1: index 0 of the ServerArray is reserved for the URI
    of the local Server, index 0 of the NamespaceArray is the OPC UA namespace,
    index 1 is reserved for the local Server, and the ApplicationUri shall be
    identical to both entries.
    """
    server_array = await _read_string_array(session_client, ua.ObjectIds.Server_ServerArray, "ServerArray")
    namespace_array = await _read_string_array(session_client, ua.ObjectIds.Server_NamespaceArray, "NamespaceArray")

    assert server_array, "Server.ServerArray must contain at least the local Server URI at index 0"
    assert server_array[0].strip(), "Server.ServerArray[0] must be a non-empty Server URI"
    assert len(namespace_array) >= 2, "Server.NamespaceArray must contain the OPC UA namespace and the local Server URI"
    assert namespace_array[0] == _OPC_UA_NAMESPACE_URI, (
        f"Server.NamespaceArray[0] must be {_OPC_UA_NAMESPACE_URI!r}, got {namespace_array[0]!r}"
    )
    assert server_array[0] == namespace_array[1], (
        f"Server.ServerArray[0] {server_array[0]!r} must equal Server.NamespaceArray[1] {namespace_array[1]!r}"
    )


@pytest.mark.xfail(
    strict=False,
    reason=(
        "Known simulator server issue: Server.ServerArray currently repeats the local "
        "Server URI (OPC 10000-5 Sec 6.3.1)."
    ),
)
async def test_server_array_entries_are_non_empty_and_unique(session_client):
    """Every ServerArray entry is a non-empty Server URI that appears only once.

    OPC 10000-5 Sec 6.3.1: each URI in the server table represents a
    globally-unique logical name for a Server, index 0 is the local Server and
    values above 0 identify remote Servers. A repeated URI would give two
    server indexes for one Server, and a remote entry equal to index 0 would
    make the local Server appear remote. Namespace URIs of information models
    published by the OPC Foundation, such as the OPC UA namespace at
    NamespaceArray[0] or companion specification namespaces, are not Server
    URIs. Other remote entries may legitimately also appear in the
    NamespaceArray, for example on an aggregating Server, so they are only
    logged.
    """
    server_array = await _read_string_array(session_client, ua.ObjectIds.Server_ServerArray, "ServerArray")
    namespace_array = await _read_string_array(session_client, ua.ObjectIds.Server_NamespaceArray, "NamespaceArray")
    assert server_array, "Server.ServerArray must contain at least the local Server URI at index 0"

    empty = [index for index, uri in enumerate(server_array) if not uri.strip()]
    repeated = sorted({uri for uri in server_array if server_array.count(uri) > 1})
    information_models = {
        uri for index, uri in enumerate(namespace_array) if index != 1 and uri.startswith(_OPC_UA_NAMESPACE_URI)
    }
    model_uris = sorted(uri for uri in server_array[1:] if uri in information_models)
    if len(server_array) > 1:
        logger.info("Server.ServerArray remote entries: %s", server_array[1:])

    assert not empty, f"Server.ServerArray entries at indexes {empty} are empty"
    assert not repeated, f"Server.ServerArray must list each Server URI once, repeated: {repeated}"
    assert not model_uris, f"Server.ServerArray must not list information model namespace URIs: {model_uris}"


async def test_endpoint_application_uri_matches_server_array_index_0(session_client):
    """Every endpoint reports the ApplicationUri held in ServerArray[0].

    OPC 10000-5 Sec 6.3.1: the ApplicationUri of an OPC UA Server shall be
    identical to the URI set in index 0 of the ServerArray.
    """
    server_array = await _read_string_array(session_client, ua.ObjectIds.Server_ServerArray, "ServerArray")
    assert server_array, "Server.ServerArray must contain at least the local Server URI at index 0"
    try:
        endpoints = await asyncio.wait_for(session_client.get_endpoints(), timeout=_OP_TIMEOUT_S)
    except ua.UaError as exc:
        pytest.fail(f"GetEndpoints failed: {exc}")
    assert endpoints, "GetEndpoints must return at least one EndpointDescription"

    mismatches = sorted(
        {
            f"{endpoint.EndpointUrl} reports {endpoint.Server.ApplicationUri!r}"
            for endpoint in endpoints
            if endpoint.Server.ApplicationUri != server_array[0]
        }
    )
    assert not mismatches, f"ApplicationUri must equal Server.ServerArray[0] {server_array[0]!r}: " + "; ".join(
        mismatches
    )


async def test_namespace_metadata_objects_describe_distinct_registered_namespaces(session_client):
    """Each NamespaceMetadata Object describes one namespace from the NamespaceArray.

    OPC 10000-5 Sec 6.3.14: NamespacesType contains NamespaceMetadataType
    Objects representing the namespaces in the Server. Sec 6.3.13: the
    NamespaceUri Property contains the namespace represented by an instance
    and the BrowseName of the instance shall be derived from that namespace.
    Two Objects describing the same namespace would give clients conflicting
    metadata for one namespace. Clients should not assume every namespace is
    listed, so missing namespaces are logged and not failed.
    """
    namespace_array = await _read_string_array(session_client, ua.ObjectIds.Server_NamespaceArray, "NamespaceArray")
    metadata_objects = await _namespace_metadata_objects(session_client)

    described: dict[str, list[str]] = {}
    for metadata_node in metadata_objects:
        uri = await _read_metadata_namespace_uri(metadata_node)
        browse_name = await asyncio.wait_for(metadata_node.read_browse_name(), timeout=_OP_TIMEOUT_S)
        described.setdefault(uri, []).append(browse_name.to_string())

    unknown = sorted(uri for uri in described if uri not in namespace_array)
    duplicated = {uri: names for uri, names in described.items() if len(names) > 1}
    missing = [uri for uri in namespace_array[1:] if uri not in described]
    if missing:
        logger.info("Namespaces without a NamespaceMetadata Object (permitted): %s", missing)

    assert not unknown, f"NamespaceMetadata Objects describe namespaces missing from Server.NamespaceArray: {unknown}"
    assert not duplicated, f"Each namespace must be described by one NamespaceMetadata Object: {duplicated}"


@pytest.mark.xfail(
    strict=False,
    reason=(
        "Known simulator server issue: NamespaceMetadata Mandatory Property "
        "StaticNodeIdTypes currently returns BadUnexpectedError on read (OPC 10000-5 Sec 6.3.13)."
    ),
)
async def test_namespace_metadata_mandatory_properties_are_readable(session_client):
    """Each NamespaceMetadata Object exposes its Mandatory Properties with a Good status.

    OPC 10000-5 Sec 6.3.13 Table 22 marks NamespaceUri, NamespaceVersion,
    NamespacePublicationDate, IsNamespaceSubset, StaticNodeIdTypes,
    StaticNumericNodeIdRange and StaticStringNodeIdPattern as Mandatory. A
    null NamespaceVersion or NamespacePublicationDate is valid when the
    namespace has no formal version or publication date, so only the status
    is checked.
    """
    metadata_objects = await _namespace_metadata_objects(session_client)

    problems: list[str] = []
    for metadata_node in metadata_objects:
        owner = (await asyncio.wait_for(metadata_node.read_browse_name(), timeout=_OP_TIMEOUT_S)).to_string()
        for property_name in _NAMESPACE_METADATA_MANDATORY_PROPERTIES:
            try:
                prop = await asyncio.wait_for(
                    metadata_node.get_child(ua.QualifiedName(property_name, 0)),
                    timeout=_OP_TIMEOUT_S,
                )
                data_value = await asyncio.wait_for(
                    prop.read_data_value(raise_on_bad_status=False),
                    timeout=_OP_TIMEOUT_S,
                )
            except ua.UaError as exc:
                problems.append(f"{owner}.{property_name}: missing ({exc})")
                continue
            status = data_value.StatusCode
            if status is not None and not status.is_good():
                problems.append(f"{owner}.{property_name}: {status.name}")

    assert not problems, "NamespaceMetadata Mandatory Properties must be present and readable: " + "; ".join(problems)
