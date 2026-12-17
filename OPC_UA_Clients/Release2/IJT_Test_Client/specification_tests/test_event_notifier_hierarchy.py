"""
OPC UA event notifier hierarchy checks.

These checks cover how a Server organises event notifiers and delivers Event
Notifications to them. They are OPC UA core probes and are not IJT conformance
unit evidence.

References:
- OPC 10000-3 Sec 7.17 HasEventSource: non-looping hierarchy, and the Server
  Object supplies all Events of the Server.
- OPC 10000-3 Sec 7.18 HasNotifier: TargetNodes are sources of Event
  Subscriptions, and an Event of the TargetNode is also provided in the SourceNode.
- OPC 10000-5 Sec 6.4.2 BaseEventType: EventId uniquely identifies a
  particular Event Notification.
"""

import asyncio
import logging

import pytest
from asyncua import ua

from helpers.event_collector import EventCollector
from helpers.event_payload import event_payload_field
from helpers.namespaces import NS_IJT_BASE, IJTTypes, ResultType, SimulateEventType
from helpers.node_discovery import get_children_by_reference

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.live, pytest.mark.opcua_core]

_SUBSCRIBE_TO_EVENTS = 0x01
_MAX_NOTIFIER_NODES = 500
_DUPLICATE_WINDOW_S = 3.0
_SERVER_FLUSH_S = 1.0
_TARGET_SERVER_TRIGGER_CANDIDATES = (
    SimulateEventType.PROGRAM_SELECTED,
    SimulateEventType.TOOL_ENABLED,
    SimulateEventType.RECEIVED_IDENTIFIER,
)


async def _read_event_notifier(node) -> int:
    data_value = await node.read_attribute(ua.AttributeIds.EventNotifier)
    value = data_value.Value.Value if data_value.Value is not None else 0
    if isinstance(value, (set, frozenset, list, tuple)):
        return sum(int(flag) for flag in value)
    return int(value or 0)


def _event_ids(events) -> list[bytes]:
    ids = []
    for event in events:
        event_id = event_payload_field(event, "EventId")
        if event_id is not None:
            ids.append(bytes(event_id))
    return ids


def _duplicates(event_ids: list[bytes]) -> list[str]:
    seen: set[bytes] = set()
    repeated: set[bytes] = set()
    for event_id in event_ids:
        if event_id in seen:
            repeated.add(event_id)
        seen.add(event_id)
    return sorted(event_id.hex() for event_id in repeated)


async def _trigger_one_event(event_trigger) -> None:
    candidates = (
        (SimulateEventType.TOOL_CONNECTED,)
        if getattr(event_trigger, "is_simulator", False)
        else _TARGET_SERVER_TRIGGER_CANDIDATES
    )
    last_skip = "No deterministic event trigger is configured"
    for candidate in candidates:
        outcome = await event_trigger.trigger_event(candidate, count=1)
        if outcome.triggered:
            return
        if outcome.skip_reason:
            last_skip = outcome.skip_reason
    pytest.skip(last_skip)


async def test_has_notifier_hierarchy_targets_are_event_sources_without_loops(session_client):
    """Every HasNotifier TargetNode below the Server Object is an Event source and the hierarchy does not loop.

    OPC 10000-3 Sec 7.18: the TargetNode of a HasNotifier Reference shall be
    an Object that is a source of Event Subscriptions, meaning its
    EventNotifier Attribute has the SubscribeToEvents bit set. OPC 10000-3
    Sec 7.17: following HasEventSource References or subtypes from a Node it
    shall never be possible to return to that Node.
    """
    server = session_client.get_node(ua.NodeId(ua.ObjectIds.Server, 0))
    problems: list[str] = []
    visited: set[ua.NodeId] = set()
    edge_count = 0

    async def walk(node, path: tuple[ua.NodeId, ...]) -> None:
        nonlocal edge_count
        for target in await get_children_by_reference(node, ua.ObjectIds.HasNotifier):
            edge_count += 1
            if target.nodeid in path:
                problems.append(f"HasNotifier loop returns to {target.nodeid.to_string()}")
                continue
            if target.nodeid in visited:
                continue
            visited.add(target.nodeid)
            if len(visited) > _MAX_NOTIFIER_NODES:
                pytest.fail(f"HasNotifier hierarchy exceeds {_MAX_NOTIFIER_NODES} Nodes")
            try:
                notifier = await _read_event_notifier(target)
            except ua.UaError as exc:
                problems.append(f"{target.nodeid.to_string()}: EventNotifier not readable ({exc})")
                continue
            if not notifier & _SUBSCRIBE_TO_EVENTS:
                problems.append(f"{target.nodeid.to_string()}: SubscribeToEvents bit not set ({notifier:#04x})")
            await walk(target, (*path, target.nodeid))

    await walk(server, (server.nodeid,))
    if edge_count == 0:
        pytest.skip(
            "The Server Object exposes no HasNotifier References (they are not required by OPC 10000-3 Sec 7.17)"
        )
    logger.info("Checked %d HasNotifier References across %d notifier Objects", edge_count, len(visited))
    assert not problems, "HasNotifier hierarchy rules not met: " + "; ".join(problems)


async def _assert_delivered_once_at_notifier_and_server(
    subscription_client, notifier_nodeid, notifier_label: str, event_type_nodeid, fire
) -> None:
    """Subscribe at the Server Object and at one notifier, fire one Event, and check delivery."""
    notifier_node = subscription_client.get_node(notifier_nodeid)
    if not await _read_event_notifier(notifier_node) & _SUBSCRIBE_TO_EVENTS:
        pytest.skip(f"{notifier_label} EventNotifier does not set SubscribeToEvents")

    server_node = subscription_client.get_node(ua.NodeId(ua.ObjectIds.Server, 0))
    event_type_node = subscription_client.get_node(event_type_nodeid)

    async with EventCollector(subscription_client) as at_server, EventCollector(subscription_client) as at_notifier:
        await at_server.subscribe(server_node, event_type_node)
        await at_notifier.subscribe(notifier_node, event_type_node)
        await fire()
        server_events = await at_server.collect(count=1, timeout_s=45.0)
        notifier_events = await at_notifier.collect(count=1, timeout_s=10.0)
        await asyncio.sleep(_DUPLICATE_WINDOW_S)
        notifier_events += at_notifier.collect_pending()
        # Let Events seen at the notifier finish publishing at the Server before draining it.
        await asyncio.sleep(_SERVER_FLUSH_S)
        server_events += at_server.collect_pending()
        dropped = at_server.dropped_event_count + at_notifier.dropped_event_count

    if dropped:
        pytest.fail(f"Local event queue dropped {dropped} notifications, so delivery cannot be assessed")
    if not server_events:
        pytest.fail("The triggered Event was not delivered at the Server Object")

    server_ids = _event_ids(server_events)
    notifier_ids = _event_ids(notifier_events)
    assert len(server_ids) == len(server_events), "Every Event Notification must carry an EventId"
    assert len(notifier_ids) == len(notifier_events), "Every Event Notification must carry an EventId"
    assert not _duplicates(server_ids), f"Server Object MonitoredItem repeated EventIds {_duplicates(server_ids)}"
    assert not _duplicates(notifier_ids), (
        f"{notifier_label} MonitoredItem repeated EventIds {_duplicates(notifier_ids)}"
    )

    if not notifier_ids:
        pytest.skip(f"The triggered Event was not raised within the {notifier_label} notifier hierarchy")
    missing_at_server = sorted(event_id.hex() for event_id in set(notifier_ids) - set(server_ids))
    assert not missing_at_server, (
        f"Events delivered at the {notifier_label} notifier were not delivered at the Server Object: "
        f"{missing_at_server}"
    )


@pytest.mark.events
async def test_events_at_joining_system_notifier_are_delivered_once_and_also_at_server(
    subscription_client, event_trigger, joining_system, ns_indices
):
    """Events seen at the JoiningSystem notifier also reach the Server Object once per MonitoredItem.

    OPC 10000-3 Sec 7.17: the Server Object is always capable of supplying all
    Events of the Server. OPC 10000-3 Sec 7.18: an Event of a notifier is
    also provided in the notifier above it. OPC 10000-5 Sec 6.4.2: the EventId
    uniquely identifies one Event Notification, so one MonitoredItem must not
    report the same EventId twice.
    """
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered on server")

    await _assert_delivered_once_at_notifier_and_server(
        subscription_client,
        joining_system.nodeid,
        "JoiningSystem",
        ua.NodeId(IJTTypes.JOINING_SYSTEM_EVENT_TYPE, ns_ijt),
        lambda: _trigger_one_event(event_trigger),
    )


@pytest.mark.events
async def test_result_ready_events_at_result_management_notifier_are_delivered_once_and_also_at_server(
    subscription_client, result_trigger, result_management, ns_indices
):
    """Result ready Events seen at the ResultManagement notifier also reach the Server Object once.

    OPC 10000-3 Sec 7.17: the Server Object is always capable of supplying all
    Events of the Server. OPC 10000-3 Sec 7.18: an Event of a notifier is
    also provided in the notifier above it. OPC 10000-5 Sec 6.4.2: the EventId
    uniquely identifies one Event Notification, so one MonitoredItem must not
    report the same EventId twice. ResultManagement is a notifier only when its
    EventNotifier Attribute sets SubscribeToEvents, otherwise the check skips.
    """
    ns_ijt = ns_indices.get(NS_IJT_BASE)
    if ns_ijt is None:
        pytest.skip("IJT Base namespace not registered on server")

    async def fire() -> None:
        outcome = await result_trigger.trigger_single(ResultType.MULTI_STEP_OK_RESULT, include_traces=False)
        if not outcome.triggered:
            pytest.skip(outcome.skip_reason or "Result trigger not available")

    await _assert_delivered_once_at_notifier_and_server(
        subscription_client,
        result_management.nodeid,
        "ResultManagement",
        ua.NodeId(IJTTypes.JOINING_SYSTEM_RESULT_READY_EVENT_TYPE, ns_ijt),
        fire,
    )
