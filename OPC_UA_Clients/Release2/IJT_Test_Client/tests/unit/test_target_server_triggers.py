"""
Unit tests for helpers/target_server_triggers.py

Tests target_server-specific trigger adapters without a live OPC UA server.
Uses mocks to simulate joining system node behavior.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from helpers.method_caller import MethodCallResult
from helpers.namespaces import BN, JoiningProcessClassification, ResultClassification
from helpers.result_collector import CorrelatedOperationOutcome, ResultEventCapture, ResultProgression
from helpers.sut_manifest import build_preset
from helpers.target_server_cu_config import build_default_profile, build_execution_profile
from helpers.target_server_triggers import (
    ManualEventTrigger,
    ManualResultTrigger,
    RunScopedEvidenceStore,
    SplitEventTrigger,
    StartSelectedJoiningResultTrigger,
    TargetServerTriggerConfigurationError,
    TargetServerTriggerOutcome,
    WorkflowActionEventTrigger,
    make_target_server_event_trigger,
    make_target_server_result_trigger,
)
from helpers.trigger import (
    ExternalEventTrigger,
    ExternalResultTrigger,
    SimulatorEventTrigger,
    SimulatorResultTrigger,
    TriggerOutcome,
)

# ---------------------------------------------------------------------------
# TargetServerTriggerOutcome
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolate_counter_run(monkeypatch):
    read_observed_epoch = StartSelectedJoiningResultTrigger._read_observed_server_epoch
    monkeypatch.setattr("helpers.target_server_triggers._COUNTER_ATTEMPTS", {})
    store = RunScopedEvidenceStore()
    monkeypatch.setattr("helpers.target_server_triggers._RUN_SCOPED_EVIDENCE", store)
    monkeypatch.setenv("IJT_MANUAL_BASELINE_CONFIRMATION", "unit-prepared-baseline")
    monkeypatch.setattr(
        StartSelectedJoiningResultTrigger,
        "_read_observed_server_epoch",
        AsyncMock(return_value=("urn:observed-server", "observed-start", "observed-build")),
    )
    yield read_observed_epoch
    store.clear()


class _RuntimeEventQueue:
    def __init__(self):
        self.queue: asyncio.Queue[SimpleNamespace] = asyncio.Queue()
        self.dropped_event_count = 0

    async def subscribe(self, *args):
        return None

    async def unsubscribe(self):
        return None

    async def collect(self, count, timeout_s):
        try:
            return [await asyncio.wait_for(self.queue.get(), timeout_s)]
        except TimeoutError:
            return []

    def collect_pending(self):
        events = []
        while not self.queue.empty():
            events.append(self.queue.get_nowait())
        return events

    def discard_pending(self):
        return len(self.collect_pending())


class _OwnedSequenceRuntime:
    """Oracle: selection emits no result, starts advance work, counter RPCs advance only the counter."""

    def __init__(
        self,
        monkeypatch,
        *,
        size=4,
        budget=6,
        counters=True,
        deferred_update=False,
        sparse_parents=False,
        counter_problem=None,
        manual=False,
    ):
        from asyncua import ua

        self.ua = ua
        self.size = size
        self.counter = 0
        self.serial = 0
        self.calls: list[str] = []
        self.manual_prompts: list[tuple[str, int | None, int, int]] = []
        self.singles = []
        self.interventions = []
        self.counters = counters
        self.deferred_update = deferred_update
        self.sparse_parents = sparse_parents
        self.counter_problem = counter_problem
        self.epoch = 0
        self.batch_result_id = ""
        self.event_serial = 0
        self.selected_program = None
        self.wrong_reset_step = False
        self.was_reset = False
        self.events = _RuntimeEventQueue()
        self.job = SimpleNamespace(
            JoiningProcessId="job",
            JoiningProcessOriginId="",
            AssociatedEntities=[],
            JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.JOB),
        )
        self.program = SimpleNamespace(
            JoiningProcessId="program",
            JoiningProcessOriginId="",
            AssociatedEntities=[],
            JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.PROGRAM),
        )
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://offline-sequence:4840"},
                "triggers": {
                    "result": {"mode": "manual_trigger" if manual else "start_selected_joining", "timeout_seconds": 1}
                },
                "workflow_execution": {
                    "approved_workflows": [
                        "counter_intervention",
                        "remote_start_multi_operation_job",
                        "remote_reset_job",
                        "remote_abort_job",
                    ],
                    "allow_discovered_processes": True,
                    "max_start_invocations": budget,
                    "max_total_start_invocations": budget,
                    "consecutive_start_delay_seconds": 0,
                    "expected_results": {"timeout_seconds": 1},
                    "evidence_reuse": {"enabled": True},
                },
                "cu_execution": {
                    "allow_manual_steps": manual,
                    "default_timeout_seconds": 1,
                    "state_changing_methods": {
                        "allowed_methods": [
                            "SelectJoiningProcess",
                            "StartSelectedJoining",
                            "IncrementJoiningProcessCounter",
                            "ResetJoiningProcess",
                            "AbortJoiningProcess",
                        ]
                    },
                    "extension_fields": {"allow_destructive_methods": True},
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "process_policy": "discover_unique",
                            "process_classification": "job",
                            "expected_result_classification": "batch",
                        }
                    ],
                },
            }
        )
        self.trigger: StartSelectedJoiningResultTrigger
        if manual:
            object.__setattr__(
                profile.cu_execution.state_changing_methods,
                "allowed_methods",
                tuple(
                    method
                    for method in profile.cu_execution.state_changing_methods.allowed_methods
                    if method != "StartSelectedJoining"
                ),
            )
            self.trigger = ManualResultTrigger(
                profile,
                allow_waiting=True,
                client=MagicMock(),
                joining_system_node=MagicMock(),
                ns_app=2,
                ns_ijt=2,
                subscription_client=MagicMock(),
            )
            write_prompt = self.trigger._write_manual_trigger_prompt

            def physical_operation(piu):
                write_prompt(piu)
                self.manual_prompts.append(
                    (
                        self.trigger._current_process_id,
                        self.trigger._manual_expected_classification,
                        self.trigger._manual_operation_index,
                        self.trigger._manual_operation_limit,
                    )
                )
                self.calls.append("ManualOperatorTrigger")
                self.operate()

            monkeypatch.setattr(self.trigger, "_write_manual_trigger_prompt", physical_operation)
        else:
            self.trigger = StartSelectedJoiningResultTrigger(
                MagicMock(), MagicMock(), 2, profile, ns_ijt=2, subscription_client=MagicMock()
            )
        self.trigger._subscription_client.get_namespace_index = AsyncMock(return_value=6)
        self.trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        self.trigger._resolve_tool_piu = AsyncMock(return_value="tool")
        self.trigger._get_joining_process_list = AsyncMock(return_value=[self.job, self.program])
        self.trigger._make_process_identification = MagicMock(
            side_effect=lambda process, **kwargs: SimpleNamespace(
                JoiningProcessId=process.JoiningProcessId,
                JoiningProcessOriginId="",
                SelectionName="",
            )
        )
        monkeypatch.setattr("helpers.result_collector.EventCollector", lambda *args: self.events)
        monkeypatch.setattr("helpers.method_caller.find_and_call_method", self.call)

    def result(self, classification, *, partial=False, references=(), counters=False, state=1):
        self.serial += 1
        metadata = SimpleNamespace(
            ResultId=f"result-{self.serial}",
            Classification=classification,
            IsPartial=partial,
            ResultState=2 if partial else state,
            StepId=f"step-{self.counter}",
            SequenceNumber=self.serial,
            AssociatedEntities=[SimpleNamespace(EntityId="tool"), SimpleNamespace(EntityId="job")],
            InterventionType=2,
        )
        if counters:
            metadata.ResultCounters = [SimpleNamespace(Name="position", CounterType=17, CounterValue=self.counter)]
        if self.sparse_parents:
            job_result_id = f"job-result-{self.epoch}"
            if classification == 1:
                metadata.AssociatedEntities = [
                    SimpleNamespace(EntityId="tool"),
                    SimpleNamespace(EntityId="program"),
                    SimpleNamespace(EntityId=self.batch_result_id, EntityType=40),
                ]
            elif classification == 3:
                metadata.ResultId = self.batch_result_id
                metadata.AssociatedEntities = [
                    SimpleNamespace(EntityId="tool"),
                    SimpleNamespace(EntityId=job_result_id, EntityType=40),
                ]
            elif classification == 4:
                metadata.ResultId = job_result_id
        return SimpleNamespace(
            ResultMetaData=metadata,
            ResultContent=[],
            References=[SimpleNamespace(ResultId=value) for value in references],
        )

    def emit(self, result):
        self.event_serial += 1
        self.events.queue.put_nowait(
            SimpleNamespace(
                EventId=f"event-{self.event_serial}".encode(),
                Result=result,
            )
        )

    def complete(self, *, state=1):
        references = [value.ResultMetaData.ResultId for value in self.singles + self.interventions]
        batch = self.result(3, references=references, counters=self.counters)
        self.emit(batch)
        parent = self.result(4, references=(batch.ResultMetaData.ResultId,), state=state)
        self.emit(parent)

    def operate(self):
        self.counter += 1
        if self.sparse_parents:
            self.batch_result_id = f"batch-{self.epoch}-{self.serial}"
        single = self.result(1)
        if self.was_reset and self.wrong_reset_step:
            single.ResultMetaData.StepId = "wrong-step"
        self.singles.append(single)
        self.emit(single)
        if self.counter >= self.size:
            self.complete()
        elif self.counters:
            batch = self.result(
                3,
                partial=self.counter_problem != "non_partial_same_id",
                references=[value.ResultMetaData.ResultId for value in self.singles + self.interventions],
                counters=True,
            )
            self.emit(batch)
            if self.sparse_parents and self.counter == 1:
                self.emit(self.result(4, partial=True, references=(batch.ResultMetaData.ResultId,)))

    async def call(self, parent, method, namespace, *args, **kwargs):
        self.calls.append(method)
        hook = kwargs.get("before_dispatch")
        if hook is not None:
            hook()
        outputs = [0, self.ua.LocalizedText("")]
        status = self.ua.StatusCodes.Good
        if method == "SelectJoiningProcess":
            selected = args[1].Value.JoiningProcessId
            self.selected_program = "program" if selected == "program" else None
        elif method == "GetSelectedJoiningProgram":
            if self.selected_program is None:
                status = self.ua.StatusCodes.Uncertain
                outputs = [SimpleNamespace(JoiningProcessId="0"), 1, self.ua.LocalizedText("No selected Program")]
            else:
                outputs = [
                    SimpleNamespace(JoiningProcessId="program", Classification=2),
                    0,
                    self.ua.LocalizedText(""),
                ]
        elif method == "StartSelectedJoining":
            self.operate()
        elif method == "IncrementJoiningProcessCounter":
            self.counter += args[2].Value
            intervention = self.result(6)
            self.interventions.append(intervention)
            self.emit(intervention)
            if not self.deferred_update:
                if self.sparse_parents:
                    if self.counter_problem not in {"same_id", "non_partial_same_id"}:
                        self.batch_result_id = f"counter-batch-{self.epoch}-{self.serial}"
                batch = self.result(
                    3,
                    partial=self.counter_problem != "non_partial_same_id",
                    references=(intervention.ResultMetaData.ResultId,),
                    counters=True,
                )
                if self.counter_problem == "wrong_delta":
                    batch.ResultMetaData.ResultCounters[0].CounterValue += 2
                self.emit(batch)
        elif method == "ResetJoiningProcess":
            self.counter = 0
            self.singles.clear()
            self.epoch += 1
            self.was_reset = True
            intervention = self.result(6)
            intervention.ResultMetaData.InterventionType = 6
            self.interventions.append(intervention)
            self.emit(intervention)
        elif method == "AbortJoiningProcess":
            self.complete(state=3)
        return MethodCallResult(
            success=status == self.ua.StatusCodes.Good,
            output=outputs,
            service_good_confirmed=not (
                method == "IncrementJoiningProcessCounter" and self.counter_problem == "unconfirmed_service"
            ),
            status_code=status,
            method_status_code=status,
            rpc_dispatched=True,
            method_name=method,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [3, 4])
async def test_unexpected_parent_terminal_stops_and_is_not_retried_by_other_consumers(monkeypatch, state):
    from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE
    from helpers.trigger import require_workflow_outcome

    runtime = _OwnedSequenceRuntime(monkeypatch, size=2)
    complete = runtime.complete
    monkeypatch.setattr(runtime, "complete", lambda **kwargs: complete(state=state))

    outcome = await runtime.trigger.trigger_batch_or_sync(ResultClassification.BATCH_RESULT)
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert outcome.execution_outcome == "failed"
    assert outcome.reason_code == "unexpected_terminal_result_state"
    assert outcome.skip_reason is not None and "expected COMPLETED (1)" in outcome.skip_reason
    assert outcome.process_settled
    assert outcome.process_progression is not None
    assert outcome.process_progression.final_result is None
    assert outcome.process_progression.terminal_result.ResultMetaData.ResultState == state
    assert not outcome.process_progression.timed_out
    assert outcome.result_progression is not None
    assert outcome.result_progression.is_complete
    assert runtime.calls.count("StartSelectedJoining") == 2
    assert _RUN_SCOPED_EVIDENCE.unfinished(runtime.trigger._profile.target.endpoint, "tool") is None
    with pytest.raises(AssertionError, match="expected COMPLETED"):
        require_workflow_outcome(outcome, "joining")

    calls = list(runtime.calls)
    for consumer in (runtime.trigger.trigger_job, runtime.trigger.trigger_abort_job, runtime.trigger.trigger_reset_job):
        dependent = await consumer()
        assert isinstance(dependent, TargetServerTriggerOutcome)
        assert dependent.reason_code == "prior_terminal_workflow_failure"
        assert dependent.execution_outcome == "blocked"
    assert runtime.calls == calls


@pytest.mark.asyncio
async def test_captured_failed_job_retains_completed_batch_and_stops_at_start_four(monkeypatch):
    from helpers.result_collector import get_result_id

    runtime = _OwnedSequenceRuntime(monkeypatch, sparse_parents=True)
    tool = "urn:example:tool:1"
    job = "job-1"
    origin = "job-origin-1"
    parent = "job-result-1"
    old_batch = "failed-batch-1"
    good_batch = "completed-batch-1"
    singles = ("single-1", "single-2", "single-3", "single-4")
    runtime.job.JoiningProcessId = job
    runtime.job.JoiningProcessOriginId = origin
    runtime.trigger._resolve_tool_piu = AsyncMock(return_value=tool)

    def captured(classification, result_id, *, partial=False, state=1, owner=None, references=()):
        entities = [SimpleNamespace(EntityId=tool, EntityType=4)]
        if owner:
            entities.append(SimpleNamespace(EntityId=owner, EntityType=40))
        if classification == 4:
            entities.append(SimpleNamespace(EntityId=job, EntityOriginId=origin, EntityType=28))
        return SimpleNamespace(
            ResultMetaData=SimpleNamespace(
                ResultId=result_id,
                Classification=classification,
                IsPartial=partial,
                ResultState=2 if partial else state,
                AssociatedEntities=entities,
            ),
            ResultContent=[],
            References=[SimpleNamespace(ResultId=value) for value in references],
        )

    owned_parent = captured(4, parent, partial=True, references=(old_batch, good_batch))
    stored_parent = captured(4, parent, partial=True, references=(old_batch,))
    runtime.trigger._read_parent_result = AsyncMock(
        side_effect=lambda result_id: stored_parent if result_id == parent else None
    )
    original_call = runtime.call

    async def replay(node, method, namespace, *args, **kwargs):
        if method != "StartSelectedJoining":
            return await original_call(node, method, namespace, *args, **kwargs)
        runtime.calls.append(method)
        kwargs["before_dispatch"]()
        operation = runtime.calls.count(method)
        assert operation <= 4, "The captured FAILED Job must prevent starts 5 and 6"
        batch = old_batch if operation <= 2 else good_batch
        runtime.emit(captured(1, singles[operation - 1], owner=batch))
        runtime.emit(
            captured(
                3,
                batch,
                partial=operation in (1, 3),
                state=4 if operation == 2 else 1,
                owner=parent,
                references=("5fd0d612-b0ed-4868-b1be-11838bcc17d6", *singles[:operation])
                if operation <= 2
                else singles[2:operation],
            )
        )
        if operation == 3:
            runtime.emit(owned_parent)
        if operation == 4:
            runtime.emit(captured(4, parent, state=4, references=(old_batch, good_batch)))
        return MethodCallResult(success=True, output=[0, runtime.ua.LocalizedText("")], rpc_dispatched=True)

    monkeypatch.setattr("helpers.method_caller.find_and_call_method", replay)
    outcome = await runtime.trigger.trigger_batch_or_sync(ResultClassification.BATCH_RESULT)
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert outcome.reason_code == "unexpected_terminal_result_state"
    assert outcome.execution_outcome == "failed"
    assert outcome.process_progression is not None
    assert get_result_id(outcome.process_progression.terminal_result) == parent
    assert "5fd0d612-b0ed-4868-b1be-11838bcc17d6" in outcome.process_progression.unresolved_reference_ids
    assert outcome.result_progression is not None
    assert get_result_id(outcome.result_progression.final_result) == good_batch
    assert outcome.result_progression.is_complete
    assert runtime.calls.count("StartSelectedJoining") == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["trigger_abort_job", "trigger_reset_job"])
async def test_failed_setup_terminal_does_not_dispatch_abort_or_reset(monkeypatch, consumer):
    runtime = _OwnedSequenceRuntime(monkeypatch, size=1)
    complete = runtime.complete
    monkeypatch.setattr(runtime, "complete", lambda **kwargs: complete(state=4))
    outcome = await getattr(runtime.trigger, consumer)()
    assert outcome.execution_outcome == "failed"
    assert outcome.reason_code == "unexpected_terminal_result_state"
    assert "AbortJoiningProcess" not in runtime.calls
    assert "ResetJoiningProcess" not in runtime.calls
    assert runtime.calls.count("StartSelectedJoining") == 1


@pytest.mark.asyncio
async def test_failed_counter_baseline_does_not_dispatch_counter(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, size=1)
    complete = runtime.complete
    monkeypatch.setattr(runtime, "complete", lambda **kwargs: complete(state=4))
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert outcome.execution_outcome == "failed"
    assert outcome.reason_code == "unexpected_terminal_result_state"
    assert "IncrementJoiningProcessCounter" not in runtime.calls
    assert runtime.calls.count("StartSelectedJoining") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["trigger_abort_job", "trigger_reset_job"])
async def test_queued_setup_failure_is_checked_immediately_before_intervention(monkeypatch, consumer):
    from helpers.result_collector import ResultCollector

    runtime = _OwnedSequenceRuntime(monkeypatch, size=1)
    emit = runtime.emit
    complete = runtime.complete
    collect = ResultCollector.collect_correlated_operation_outcome
    held = []

    def hold_parent(result):
        if result.ResultMetaData.Classification == 4:
            held.append(result)
        else:
            emit(result)

    async def release_after_collection(*args, **kwargs):
        observation = await collect(*args, **kwargs)
        if held:
            emit(held.pop())
        return observation

    monkeypatch.setattr(runtime, "emit", hold_parent)
    monkeypatch.setattr(runtime, "complete", lambda **kwargs: complete(state=4))
    monkeypatch.setattr(ResultCollector, "collect_correlated_operation_outcome", release_after_collection)
    outcome = await getattr(runtime.trigger, consumer)()
    assert outcome.execution_outcome == "failed"
    assert outcome.reason_code == "unexpected_terminal_result_state"
    assert outcome.process_progression.terminal_result.ResultMetaData.ResultState == 4
    assert "AbortJoiningProcess" not in runtime.calls
    assert "ResetJoiningProcess" not in runtime.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [3, 4])
async def test_explicit_configured_terminal_state_qualifies_without_changing_defaults(monkeypatch, state):
    runtime = _OwnedSequenceRuntime(monkeypatch, size=1)
    object.__setattr__(
        runtime.trigger._profile.workflow_execution.expected_results, "expected_terminal_result_state", state
    )
    complete = runtime.complete
    monkeypatch.setattr(runtime, "complete", lambda **kwargs: complete(state=state))
    outcome = await runtime.trigger.trigger_job()
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert outcome.triggered
    assert outcome.process_progression is not None
    assert outcome.process_progression.is_complete
    assert runtime.calls.count("StartSelectedJoining") == 1


@pytest.mark.asyncio
async def test_abort_wrong_terminal_state_is_a_violation_not_missing_evidence(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch)
    complete = runtime.complete
    monkeypatch.setattr(runtime, "complete", lambda **kwargs: complete(state=4))
    outcome = await runtime.trigger.trigger_abort_job()
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert outcome.execution_outcome == "failed"
    assert outcome.reason_code == "unexpected_terminal_result_state"
    assert outcome.skip_reason is not None and "expected ABORTED (3)" in outcome.skip_reason
    assert outcome.process_settled
    assert runtime.calls.count("StartSelectedJoining") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["during_context_check", "after_extra_start"])
async def test_late_failed_terminal_stops_without_falsely_settling_an_extra_start(monkeypatch, delivery):
    from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE

    runtime = _OwnedSequenceRuntime(monkeypatch, size=2)
    emit = runtime.emit
    complete = runtime.complete
    held = []

    def hold_parent(result):
        if result.ResultMetaData.Classification == 4:
            held.append(result)
        else:
            emit(result)

    monkeypatch.setattr(runtime, "emit", hold_parent)
    monkeypatch.setattr(runtime, "complete", lambda **kwargs: complete(state=4))
    if delivery == "during_context_check":
        context_current = runtime.trigger._target_context_current

        async def check(*args):
            current = await context_current(*args)
            if held:
                emit(held.pop())
            return current

        monkeypatch.setattr(runtime.trigger, "_target_context_current", check)
    else:
        call = runtime.call

        async def delayed(node, method, namespace, *args, **kwargs):
            if method == "StartSelectedJoining" and held:
                runtime.calls.append(method)
                kwargs["before_dispatch"]()
                emit(held.pop())
                return MethodCallResult(success=True, output=[0, runtime.ua.LocalizedText("")], rpc_dispatched=True)
            return await call(node, method, namespace, *args, **kwargs)

        monkeypatch.setattr("helpers.method_caller.find_and_call_method", delayed)
    outcome = await runtime.trigger.trigger_job()
    assert isinstance(outcome, TargetServerTriggerOutcome)
    settled = delivery == "during_context_check"
    assert outcome.reason_code == "unexpected_terminal_result_state"
    assert outcome.execution_outcome == ("failed" if settled else "inconclusive")
    assert outcome.process_settled is settled
    assert runtime.calls.count("StartSelectedJoining") == (2 if settled else 3)
    assert (_RUN_SCOPED_EVIDENCE.unfinished(runtime.trigger._profile.target.endpoint, "tool") is None) is settled


@pytest.mark.asyncio
async def test_failed_counter_continuation_cannot_turn_verified_delta_into_a_pass(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch)
    complete = runtime.complete
    monkeypatch.setattr(runtime, "complete", lambda **kwargs: complete(state=4))
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert outcome.execution_outcome == "failed"
    assert outcome.reason_code == "unexpected_terminal_result_state"
    assert not outcome.triggered
    assert outcome.process_settled
    assert runtime.calls.count("StartSelectedJoining") == 3
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 1


@pytest.mark.asyncio
async def test_failed_intervention_is_preserved_without_continuation_or_false_parent_settlement(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch)
    emit = runtime.emit

    def failed_intervention(result):
        if result.ResultMetaData.Classification == 6:
            result.ResultMetaData.ResultState = 4
        emit(result)

    monkeypatch.setattr(runtime, "emit", failed_intervention)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert outcome.execution_outcome == "failed"
    assert outcome.reason_code == "unexpected_terminal_result_state"
    assert outcome.result_progression is not None
    assert outcome.result_progression.terminal_result.ResultMetaData.ResultState == 4
    assert not outcome.process_settled
    assert runtime.calls.count("StartSelectedJoining") == 1
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 1


@pytest.mark.asyncio
async def test_completed_parent_with_missing_children_reports_evidence_gap_without_more_starts(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, size=1)
    object.__setattr__(runtime.trigger._profile.workflow_execution.expected_results, "timeout_seconds", 0.05)
    original_emit = runtime.emit

    def emit(result):
        if result.ResultMetaData.Classification == ResultClassification.JOB_RESULT:
            result.References.append(SimpleNamespace(ResultId="unpublished-child"))
        original_emit(result)

    monkeypatch.setattr(runtime, "emit", emit)

    outcome = await runtime.trigger.trigger_job()

    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert not outcome.triggered
    assert outcome.reason_code == "result_evidence_incomplete"
    assert outcome.process_progression is not None
    assert outcome.result_progression is not None
    assert outcome.skip_reason is not None
    assert outcome.process_progression.final_result is not None
    assert not outcome.result_progression.is_complete
    assert "A completed result with requested classification 4 was captured" in outcome.skip_reason
    assert "Missing referenced ResultIds: unpublished-child" in outcome.skip_reason
    assert runtime.calls.count("StartSelectedJoining") == 1
    assert runtime.trigger._unfinished_process_outcome("tool") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [3, 5])
@pytest.mark.parametrize("sparse_parents", [False, True])
async def test_reset_experiment_finishes_its_restarted_parent_with_real_capture(size, sparse_parents, monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, size=size, sparse_parents=sparse_parents)
    outcome = await runtime.trigger.trigger_reset_job()
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert outcome.triggered
    assert outcome.process_settled
    assert outcome.starts_issued == size + 1
    assert runtime.calls.count("ResetJoiningProcess") == 1
    assert runtime.calls.count("StartSelectedJoining") == size + 1
    assert runtime.trigger._unfinished_process_outcome("tool") is None


@pytest.mark.asyncio
async def test_baseline_start_that_finishes_parent_does_not_begin_counter_or_another_job(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, size=1)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert not outcome.triggered
    assert outcome.reason_code == "counter_parent_completed_before_mutation"
    assert outcome.process_settled
    assert runtime.calls.count("StartSelectedJoining") == 1
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 0
    import helpers.target_server_triggers as module

    assert module._RUN_SCOPED_EVIDENCE._owners == {}


@pytest.mark.asyncio
async def test_reset_budget_exhaustion_never_passes_or_resets_again(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, size=5, budget=3)
    outcome = await runtime.trigger.trigger_reset_job()
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert not outcome.triggered
    assert outcome.execution_outcome == "inconclusive"
    assert runtime.calls.count("StartSelectedJoining") == 3
    assert runtime.calls.count("ResetJoiningProcess") == 1
    assert runtime.trigger._unfinished_process_outcome("tool") is not None


@pytest.mark.asyncio
async def test_reset_wrong_observed_step_is_failed_without_additional_starts(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch)
    runtime.wrong_reset_step = True
    outcome = await runtime.trigger.trigger_reset_job()
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert not outcome.triggered
    assert outcome.execution_outcome == "failed"
    assert outcome.mutation_attempted
    assert runtime.calls.count("StartSelectedJoining") == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [3, 5])
@pytest.mark.parametrize("sparse_parents", [False, True])
async def test_counter_acquires_active_baseline_then_measures_before_completion_starts(
    size, sparse_parents, monkeypatch
):
    runtime = _OwnedSequenceRuntime(monkeypatch, size=size, sparse_parents=sparse_parents)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert outcome.triggered
    assert outcome.process_settled
    assert outcome.pre_trigger_baseline["counter_delta_verified"]
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 1
    assert runtime.calls.count("StartSelectedJoining") == size - 1
    assert runtime.calls.index("StartSelectedJoining") < runtime.calls.index("IncrementJoiningProcessCounter")
    assert runtime.trigger._unfinished_process_outcome("tool") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,foreign", [(True, False), (False, False), (True, True), (False, True)])
async def test_toolless_counter_uses_prebound_station_and_settles_without_retry(configured, foreign, monkeypatch):
    from dataclasses import replace

    runtime = _OwnedSequenceRuntime(monkeypatch, size=4)
    profile = runtime.trigger._profile
    runtime.trigger._profile = replace(
        profile,
        cu_execution=replace(
            profile.cu_execution,
            counter_effects=(replace(profile.cu_execution.counter_effects[0], verify_delta=True),),
        ),
    )
    if configured:
        profile = runtime.trigger._profile
        runtime.trigger._profile = replace(
            profile,
            selection=replace(
                profile.selection,
                tool=replace(
                    profile.selection.tool,
                    policy="exact_match",
                    product_instance_uri="tool",
                    virtual_station_product_instance_uri="station",
                ),
            ),
        )
    original = runtime.result

    def station_result(classification, **kwargs):
        result = original(classification, **kwargs)
        after_counter = "IncrementJoiningProcessCounter" in runtime.calls
        entities = result.ResultMetaData.AssociatedEntities
        for entity in entities:
            entity.EntityType = 4 if entity.EntityId == "tool" else 28
        if after_counter and classification in (3, 4, 6):
            entities[:] = [entity for entity in entities if entity.EntityId != "tool"]
        entities.append(
            SimpleNamespace(EntityType=41, EntityId="foreign-station" if foreign and after_counter else "station")
        )
        return result

    runtime.result = station_result
    outcome = await runtime.trigger.trigger_counter_method("IncrementJoiningProcessCounter")
    assert outcome.triggered is (not foreign)
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 1
    if foreign:
        assert outcome.reason_code == "counter_result_context_mismatch"
        await runtime.trigger.trigger_counter_effect(verify_delta=True)
        assert runtime.calls.count("IncrementJoiningProcessCounter") == 1
    else:
        assert outcome.process_settled
        assert outcome.pre_trigger_baseline["counter_delta_verified"]
        assert outcome.pre_trigger_baseline["virtual_station_product_instance_uri"] == "station"
        assert runtime.calls.count("StartSelectedJoining") == 3


@pytest.mark.parametrize(
    "entities,station,expected",
    [
        ([(41, "station"), (28, "job")], "station", True),
        ([(41, "station"), (28, "other-job")], "station", False),
        ([(41, "other-station"), (28, "job")], "station", False),
        ([(41, "station"), (28, "job")], "", False),
        ([(41, "station"), (41, "other-station"), (28, "job")], "station", False),
        ([(4, "other-tool"), (41, "station"), (28, "job")], "station", False),
        ([(4, "tool"), (28, "job")], "", True),
        ([(36, "station"), (28, "job")], "station", False),
    ],
)
def test_counter_station_correlation_requires_selected_asset_and_process(entities, station, expected):
    result = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            AssociatedEntities=[SimpleNamespace(EntityType=kind, EntityId=identity) for kind, identity in entities]
        )
    )
    assert StartSelectedJoiningResultTrigger._counter_result_matches_context(result, "tool", "job", station) is expected


@pytest.mark.parametrize("tool_id,matched", [("", True), ("other-tool", False)])
def test_counter_journal_reports_bound_station_instead_of_missing_tool(tool_id, matched):
    trigger = StartSelectedJoiningResultTrigger(
        MagicMock(), MagicMock(), 2, build_execution_profile({"schema_version": 1})
    )
    trigger._record_workflow_action = MagicMock()
    entities = [SimpleNamespace(EntityType=41, EntityId="station"), SimpleNamespace(EntityType=28, EntityId="job")]
    if tool_id:
        entities.append(SimpleNamespace(EntityType=4, EntityId=tool_id))
    result = SimpleNamespace(
        ResultMetaData=SimpleNamespace(AssociatedEntities=entities), ResultContent=[], References=[]
    )
    trigger._observe_result("tool", "job", "", result, False, counter_virtual_station_uri="station")
    recorded = trigger._record_workflow_action.call_args.kwargs
    assert recorded["context_match"] is matched
    assert recorded["context_match_scope"] == "direct_counter_process_identity"
    assert recorded["rejection_reason"] == ("" if matched else "selected_asset_identity_mismatch")


@pytest.mark.asyncio
@pytest.mark.parametrize("size,budget", [(4, 6), (7, 3)])
async def test_sparse_parent_normal_joining_completes_or_stops_at_unchanged_ceiling(size, budget, monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, size=size, budget=budget, sparse_parents=True)
    outcome = await runtime.trigger.trigger_batch_or_sync(ResultClassification.BATCH_RESULT)
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert outcome.triggered is (size <= budget)
    assert runtime.calls.count("StartSelectedJoining") == min(size, budget)
    assert runtime.calls.count("SelectJoiningProcess") == 1
    assert runtime.calls.count("ResetJoiningProcess") == 0
    assert (runtime.trigger._unfinished_process_outcome("tool") is None) is (size <= budget)
    if size <= budget:
        assert outcome.result_progression is not None
        assert outcome.process_progression is not None
        assert outcome.result_progression.final_result.ResultMetaData.Classification == 3
        assert outcome.process_progression.final_result.ResultMetaData.Classification == 4
    else:
        assert outcome.execution_outcome == "inconclusive"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem,budget,settled,verdict",
    [
        ("wrong_delta", 6, True, "failed"),
        ("wrong_delta", 2, False, "failed"),
        ("non_partial_same_id", 6, True, "inconclusive"),
        ("unconfirmed_service", 6, False, "inconclusive"),
    ],
)
async def test_counter_qualification_does_not_replace_safe_settlement_or_retry_uncertain_effects(
    problem, budget, settled, verdict, monkeypatch
):
    runtime = _OwnedSequenceRuntime(monkeypatch, sparse_parents=True, budget=budget, counter_problem=problem)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert not outcome.triggered
    assert outcome.execution_outcome == verdict
    assert outcome.process_settled is settled
    assert (runtime.trigger._unfinished_process_outcome("tool") is None) is settled
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 1
    assert runtime.calls.count("StartSelectedJoining") <= budget
    if problem == "unconfirmed_service":
        assert runtime.calls.count("StartSelectedJoining") == 1
    before = list(runtime.calls)
    repeated = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert not repeated.triggered
    assert runtime.calls == before


@pytest.mark.asyncio
async def test_counter_intervention_supports_same_result_id_partial_updates_and_configured_terminal_state(monkeypatch):
    from dataclasses import replace

    from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE

    runtime = _OwnedSequenceRuntime(monkeypatch, sparse_parents=True, budget=6, counter_problem="same_id")
    effect = replace(runtime.trigger._profile.cu_execution.counter_effects[0], expected_terminal_result_state=4)
    object.__setattr__(runtime.trigger._profile.cu_execution, "counter_effects", (effect,))
    complete = runtime.complete
    monkeypatch.setattr(runtime, "complete", lambda **kwargs: complete(state=4))

    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert outcome.triggered is True
    assert outcome.execution_outcome == "passed"
    assert outcome.process_settled is True
    assert outcome.pre_trigger_baseline["counter_delta_verified"] is True
    assert runtime.trigger._unfinished_process_outcome("tool") is None
    assert _RUN_SCOPED_EVIDENCE.terminal_failure(runtime.trigger._profile.target.endpoint, "tool") is None
    assert (await runtime.trigger.get_reusable_progression(ResultClassification.JOB_RESULT)) is None


@pytest.mark.asyncio
async def test_counter_does_not_use_post_start_update_as_isolated_delta(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, deferred_update=True)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert not outcome.triggered
    assert outcome.reason_code == "counter_delta_update_unavailable"
    assert outcome.process_settled
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 1
    assert runtime.counter == runtime.size
    assert runtime.trigger._unfinished_process_outcome("tool") is None


@pytest.mark.asyncio
async def test_missing_counter_metadata_settles_owned_setup_without_counter_call(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, counters=False)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert not outcome.triggered
    assert outcome.process_settled
    assert outcome.reason_code == "counter_delta_baseline_unavailable"
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 0
    assert runtime.calls.count("StartSelectedJoining") == runtime.size
    import helpers.target_server_triggers as module

    assert module._COUNTER_ATTEMPTS == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["method", "workflow"])
async def test_counter_baseline_does_not_start_without_both_approvals(missing, monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch)
    if missing == "method":
        object.__setattr__(
            runtime.trigger._profile.cu_execution.state_changing_methods,
            "allowed_methods",
            ("SelectJoiningProcess", "IncrementJoiningProcessCounter"),
        )
    else:
        object.__setattr__(runtime.trigger._profile.workflow_execution, "approved_workflows", ("counter_intervention",))
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert not outcome.triggered
    assert runtime.calls.count("StartSelectedJoining") == 0
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_drain_seconds", [0, 0.01])
async def test_manual_job_clears_operator_deadline_before_reference_closure(monkeypatch, terminal_drain_seconds):
    from helpers.result_collector import ResultCollector

    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True)
    object.__setattr__(
        runtime.trigger._profile.workflow_execution, "consecutive_start_delay_seconds", terminal_drain_seconds
    )
    collect_progression = ResultCollector.collect_progression
    completion_budgets = []

    async def collect_after_operation(collector, *args, **kwargs):
        assert runtime.trigger._manual_operation_deadline is None
        completion_budgets.append(kwargs["timeout_s"])
        return await collect_progression(collector, *args, **kwargs)

    monkeypatch.setattr(ResultCollector, "collect_progression", collect_after_operation)
    outcome = await runtime.trigger.trigger_job()

    assert outcome.triggered, outcome.skip_reason
    assert completion_budgets == [1]
    assert runtime.calls.count("ManualOperatorTrigger") == runtime.size
    assert "StartSelectedJoining" not in runtime.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("requested,missing", [(3, "sibling"), (4, "sibling"), (3, "requested_child")])
async def test_child_workflow_does_not_wait_for_unrelated_parent_references(monkeypatch, requested, missing):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True, size=1)
    emit = runtime.emit

    def emit_with_missing_reference(result):
        classification = result.ResultMetaData.Classification
        if (missing == "sibling" and classification == 4) or (missing == "requested_child" and classification == 3):
            result.References.append(SimpleNamespace(ResultId="uncaptured-result"))
        emit(result)

    monkeypatch.setattr(runtime, "emit", emit_with_missing_reference)
    if requested == 3 and missing == "sibling":
        collect = runtime.events.collect

        async def no_redundant_wait(*args, **kwargs):
            assert not runtime.events.queue.empty(), "Waited for an unrelated historical Job child"
            return await collect(*args, **kwargs)

        monkeypatch.setattr(runtime.events, "collect", no_redundant_wait)
    outcome = await (
        runtime.trigger.trigger_job() if requested == 4 else runtime.trigger.trigger_batch_or_sync(requested)
    )
    assert isinstance(outcome, TargetServerTriggerOutcome)
    if requested == 3 and missing == "sibling":
        assert outcome.triggered, outcome.skip_reason
        assert outcome.result_progression is not None
        assert outcome.process_progression is not None
        assert outcome.result_progression.is_complete
        assert not outcome.process_progression.is_complete
        assert outcome.process_progression.unresolved_reference_ids == ("uncaptured-result",)
    else:
        assert not outcome.triggered
        assert outcome.skip_reason is not None
        assert "evidence" in outcome.skip_reason.lower()
    assert runtime.calls.count("ManualOperatorTrigger") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tty,opt_out,forwarded", [(True, False, False), (True, True, False), (False, False, False), (False, False, True)]
)
async def test_new_action_alert_and_global_number_are_not_repeated_by_waiting(
    monkeypatch, capsys, tty, opt_out, forwarded
):
    from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE

    monkeypatch.setattr("sys.stdout.isatty", lambda: tty)
    monkeypatch.setenv("IJT_NO_BELL", "1" if opt_out else "0")
    monkeypatch.setenv("IJT_MANUAL_INTERACTIVE", "1" if forwarded else "0")
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True, size=1)
    before = _RUN_SCOPED_EVIDENCE.manual_operator_summary()["prompts"]
    assert isinstance(before, int)
    first = await runtime.trigger.trigger_job()
    runtime.singles.clear()
    runtime.interventions.clear()
    runtime.counter = 0
    second = await runtime.trigger.trigger_job()
    assert first.triggered and second.triggered
    output = capsys.readouterr().out
    assert f"Action #{before + 1}" in output
    assert f"Action #{before + 2}" in output
    assert output.count("\a") == (2 if (tty or forwarded) and not opt_out else 0)
    summary = _RUN_SCOPED_EVIDENCE.manual_operator_summary()
    assert summary["prompts"] == before + 2
    assert summary["unconfirmed"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", ["success", "failure", "cancelled", "automatic"])
async def test_parent_verification_feedback_never_requests_another_action_and_always_stops(
    monkeypatch, capsys, completion
):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=completion != "automatic")
    monkeypatch.setattr("helpers.target_server_triggers._MANUAL_WAIT_STATUS_INTERVAL_S", 0.001)
    entered = asyncio.Event()

    async def verify():
        entered.set()
        await asyncio.sleep(0.01)
        if completion == "failure":
            raise RuntimeError("reference read failed")
        return "verified"

    task = asyncio.create_task(runtime.trigger._verify_manual_evidence(verify()))
    await entered.wait()
    if completion == "cancelled":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif completion == "failure":
        with pytest.raises(RuntimeError, match="reference read failed"):
            await task
    else:
        assert await task == "verified"
    output = capsys.readouterr().out
    if completion == "automatic":
        assert not output
    else:
        assert "VERIFYING PARENT/REFERENCE EVIDENCE - DO NOT TIGHTEN" in output
    assert "ACTION REQUIRED" not in output
    assert "\a" not in output
    await asyncio.sleep(0.005)
    assert not capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize("sparse_parents", [False, True])
@pytest.mark.parametrize(
    "consumer,method,operations",
    [
        ("trigger_counter_effect", "IncrementJoiningProcessCounter", 3),
        ("trigger_abort_job", "AbortJoiningProcess", 1),
        ("trigger_reset_job", "ResetJoiningProcess", 5),
    ],
)
async def test_manual_sequence_workflows_use_physical_operations_not_remote_start(
    consumer, method, operations, sparse_parents, monkeypatch, capsys
):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True, sparse_parents=sparse_parents)
    observation_budgets = []

    async def method_call(parent, name, namespace, *args, **kwargs):
        if name == method:
            observation_budgets.append(runtime.trigger.active_result_timeout_s)
        return await runtime.call(parent, name, namespace, *args, **kwargs)

    monkeypatch.setattr("helpers.method_caller.find_and_call_method", method_call)
    kwargs = {"verify_delta": True} if consumer == "trigger_counter_effect" else {}
    outcome = await getattr(runtime.trigger, consumer)(**kwargs)

    assert outcome.triggered, outcome.skip_reason
    assert outcome.process_settled
    assert outcome.trigger_mode == "manual_trigger"
    assert runtime.calls.count(method) == 1
    assert observation_budgets == [1]
    assert "StartSelectedJoining" not in runtime.calls
    assert runtime.calls.count("ManualOperatorTrigger") == operations
    assert [prompt[2] for prompt in runtime.manual_prompts] == list(range(1, operations + 1))
    assert all(prompt[0] == "job" and prompt[1] is not None and prompt[3] == 6 for prompt in runtime.manual_prompts)
    assert runtime.trigger._unfinished_process_outcome("tool") is None
    feedback = capsys.readouterr().out
    assert feedback.count("tightening confirmed.") == operations
    assert "WORKFLOW COMPLETE" in feedback
    assert "RUN STOPPED" not in feedback
    if consumer == "trigger_counter_effect":
        assert outcome.pre_trigger_baseline["counter_delta_verified"]
        assert runtime.calls.index("ManualOperatorTrigger") < runtime.calls.index(method)


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["trigger_counter_effect", "trigger_abort_job", "trigger_reset_job"])
@pytest.mark.parametrize("missing", ["guided", "manual_steps"])
async def test_manual_sequence_workflows_do_not_actuate_without_operator_permission(consumer, missing, monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True)
    if missing == "guided":
        runtime.trigger._allow_waiting = False
    else:
        object.__setattr__(runtime.trigger._profile.cu_execution, "allow_manual_steps", False)
    kwargs = {"verify_delta": True} if consumer == "trigger_counter_effect" else {}
    outcome = await getattr(runtime.trigger, consumer)(**kwargs)

    assert not outcome.triggered
    assert not runtime.manual_prompts
    assert not any(
        method in runtime.calls
        for method in (
            "StartSelectedJoining",
            "IncrementJoiningProcessCounter",
            "AbortJoiningProcess",
            "ResetJoiningProcess",
        )
    )


@pytest.mark.asyncio
async def test_manual_counter_missing_metadata_finishes_setup_without_counter_mutation(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True, counters=False)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)

    assert not outcome.triggered
    assert outcome.reason_code == "counter_delta_baseline_unavailable"
    assert outcome.process_settled
    assert runtime.calls.count("ManualOperatorTrigger") == runtime.size
    assert "StartSelectedJoining" not in runtime.calls
    assert "IncrementJoiningProcessCounter" not in runtime.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("with_stop_callback", [False, True])
async def test_manual_counter_unconfirmed_baseline_stops_without_mutating_or_reprompting(
    with_stop_callback, monkeypatch
):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True)
    monkeypatch.setattr(runtime, "emit", lambda result: None)
    object.__setattr__(runtime.trigger._profile.workflow_execution.expected_results, "timeout_seconds", 0.02)
    stops = []
    if with_stop_callback:
        runtime.trigger._manual_stop_callback = lambda outcome, fail_active_test: stops.append(outcome)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)

    assert not outcome.triggered
    assert outcome.reason_code == "manual_trigger_result_unconfirmed"
    assert runtime.calls.count("ManualOperatorTrigger") == 1
    assert "StartSelectedJoining" not in runtime.calls
    assert "IncrementJoiningProcessCounter" not in runtime.calls
    assert len(stops) == int(with_stop_callback)


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["trigger_counter_effect", "trigger_abort_job", "trigger_reset_job"])
@pytest.mark.parametrize("error", [asyncio.CancelledError, KeyboardInterrupt])
async def test_manual_sequence_interruption_retains_operator_context_and_stops(consumer, error, monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True)
    stops = []
    runtime.trigger._manual_stop_callback = lambda outcome, fail_active_test: stops.append((outcome, fail_active_test))

    def interrupted_operation():
        raise error()

    monkeypatch.setattr(runtime, "operate", interrupted_operation)
    kwargs = {"verify_delta": True} if consumer == "trigger_counter_effect" else {}
    with pytest.raises(error):
        await getattr(runtime.trigger, consumer)(**kwargs)

    assert len(stops) == 1
    outcome, fail_active_test = stops[0]
    assert outcome.reason_code == "manual_trigger_aborted"
    assert outcome.product_instance_uri == "tool"
    assert outcome.joining_process_id == "job"
    assert outcome.mutation_attempted
    assert fail_active_test is (error is asyncio.CancelledError)
    assert runtime.calls.count("ManualOperatorTrigger") == 1
    assert not any(
        method in runtime.calls
        for method in (
            "StartSelectedJoining",
            "IncrementJoiningProcessCounter",
            "AbortJoiningProcess",
            "ResetJoiningProcess",
        )
    )


@pytest.mark.asyncio
async def test_manual_counter_catalog_change_before_baseline_does_not_prompt_or_mutate(monkeypatch):
    from helpers.result_collector import ResultCollector

    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True)
    collect = ResultCollector.collect_evidence

    async def changed_catalog(collector, *args, **kwargs):
        capture = await collect(collector, *args, **kwargs)
        runtime.trigger._get_joining_process_list = AsyncMock(return_value=[runtime.program])
        return capture

    monkeypatch.setattr(ResultCollector, "collect_evidence", changed_catalog)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)

    assert not outcome.triggered
    assert outcome.reason_code == "target_changed"
    assert not runtime.manual_prompts
    assert "IncrementJoiningProcessCounter" not in runtime.calls


@pytest.mark.asyncio
async def test_manual_counter_permission_withdrawn_before_actuation_does_not_prompt_or_mutate(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True)
    actuate = runtime.trigger._start_selected_joining

    async def no_longer_guided(*args, **kwargs):
        runtime.trigger._allow_waiting = False
        return await actuate(*args, **kwargs)

    monkeypatch.setattr(runtime.trigger, "_start_selected_joining", no_longer_guided)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)

    assert not outcome.triggered
    assert outcome.reason_code == "counter_baseline_start_unconfirmed"
    assert not runtime.manual_prompts
    assert "IncrementJoiningProcessCounter" not in runtime.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["multiple_counters", "invalid_counter_value", "invalid_counter_type"])
async def test_manual_counter_invalid_baseline_finishes_owned_setup_without_counter_call(problem, monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True)
    result = runtime.result

    def invalid_baseline(classification, **kwargs):
        observed = result(classification, **kwargs)
        if kwargs.get("counters") and runtime.counter == 1:
            counter = observed.ResultMetaData.ResultCounters[0]
            if problem == "multiple_counters":
                observed.ResultMetaData.ResultCounters.append(
                    SimpleNamespace(Name="another-counter", CounterType=18, CounterValue=1)
                )
            elif problem == "invalid_counter_value":
                counter.CounterValue = "invalid"
            else:
                counter.CounterType = "invalid"
        return observed

    monkeypatch.setattr(runtime, "result", invalid_baseline)
    outcome = await runtime.trigger.trigger_counter_effect(verify_delta=True)

    assert not outcome.triggered
    assert outcome.reason_code == (
        "counter_delta_baseline_ambiguous" if problem == "multiple_counters" else "counter_baseline_data_invalid"
    )
    assert outcome.process_settled
    assert runtime.calls.count("ManualOperatorTrigger") == runtime.size
    assert "IncrementJoiningProcessCounter" not in runtime.calls
    assert "StartSelectedJoining" not in runtime.calls


@pytest.mark.asyncio
async def test_manual_reset_requires_two_operation_budget_before_selection(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True, budget=1)
    outcome = await runtime.trigger.trigger_reset_job()

    assert not outcome.triggered
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert outcome.reason_code == "reset_experiment_budget_unavailable"
    assert not runtime.manual_prompts
    assert not runtime.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence", [None, "invalid", True])
async def test_manual_reset_rejects_invalid_restart_sequence_without_another_operation(sequence, monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True)
    result = runtime.result

    def invalid_restart(classification, **kwargs):
        observed = result(classification, **kwargs)
        if runtime.was_reset and classification == ResultClassification.SINGLE_RESULT:
            observed.ResultMetaData.SequenceNumber = sequence
        return observed

    monkeypatch.setattr(runtime, "result", invalid_restart)
    outcome = await runtime.trigger.trigger_reset_job()

    assert not outcome.triggered
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert outcome.reason_code == "reset_step_evidence_invalid"
    assert outcome.execution_outcome == "failed"
    assert runtime.calls.count("ManualOperatorTrigger") == 2
    assert runtime.calls.count("ResetJoiningProcess") == 1
    assert "StartSelectedJoining" not in runtime.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["trigger_counter_effect", "trigger_reset_job"])
async def test_manual_sequence_failed_parent_is_not_converted_into_a_pass(consumer, monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True, size=1 if consumer == "trigger_counter_effect" else 4)
    complete = runtime.complete
    operate = runtime.operate

    if consumer == "trigger_counter_effect":
        monkeypatch.setattr(runtime, "complete", lambda **kwargs: complete(state=4))
    else:

        def failed_restart():
            operate()
            if runtime.was_reset:
                complete(state=4)

        monkeypatch.setattr(runtime, "operate", failed_restart)
    kwargs = {"verify_delta": True} if consumer == "trigger_counter_effect" else {}
    outcome = await getattr(runtime.trigger, consumer)(**kwargs)

    assert not outcome.triggered
    assert outcome.reason_code == "unexpected_terminal_result_state"
    assert outcome.execution_outcome == "failed"
    assert runtime.calls.count("ManualOperatorTrigger") == (1 if consumer == "trigger_counter_effect" else 2)
    assert "IncrementJoiningProcessCounter" not in runtime.calls
    assert "StartSelectedJoining" not in runtime.calls


@pytest.mark.parametrize(
    "missing,reason",
    [
        ("guided", "requires guided mode"),
        ("manual_steps", "requires guided mode"),
        ("tool", "resolved Tool PIU"),
        ("process", "joining process ID"),
        ("classification", "expected classification"),
        ("budget", "budget exhausted"),
    ],
)
def test_manual_actuator_rejects_incomplete_or_unapproved_requests(missing, reason, monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True)
    trigger = runtime.trigger
    trigger._current_process_id = "job"
    trigger._manual_expected_classification = ResultClassification.JOB_RESULT
    trigger._last_method_result = object()
    piu = "tool"
    if missing == "guided":
        trigger._allow_waiting = False
    elif missing == "manual_steps":
        object.__setattr__(trigger._profile.cu_execution, "allow_manual_steps", False)
    elif missing == "tool":
        piu = ""
    elif missing == "process":
        trigger._current_process_id = ""
    elif missing == "classification":
        trigger._manual_expected_classification = None
    else:
        trigger._start_attempts = trigger._profile.workflow_execution.max_total_start_invocations

    assert not trigger._request_manual_trigger(piu)
    assert reason in trigger._last_method_failure
    assert trigger._last_method_result is None
    assert not runtime.manual_prompts
    assert not runtime.calls


@pytest.mark.parametrize("error", [AttributeError, OSError])
def test_manual_prompt_remains_readable_when_terminal_detection_fails(error, capsys, monkeypatch):
    trigger = ManualResultTrigger(build_preset("manual_trigger").to_execution_profile())

    def unavailable_terminal():
        raise error("terminal unavailable")

    monkeypatch.setattr("sys.stdout.isatty", unavailable_terminal)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    trigger._write_manual_trigger_prompt("tool")
    prompt = capsys.readouterr().out

    assert "ACTION REQUIRED: PRESS TOOL TRIGGER NOW - ONCE" in prompt
    assert "Do NOT tighten again until a NEW numbered ACTION REQUIRED prompt." in prompt
    assert "\x1b[" not in prompt


@pytest.mark.asyncio
async def test_manual_workflow_rejects_ambiguous_multi_process_scope_without_actuation(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch, manual=True)
    object.__setattr__(runtime.trigger._profile.selection.joining_process, "policy", "all_compatible")
    object.__setattr__(runtime.trigger._profile.workflow_execution, "max_candidates", 2)
    other = SimpleNamespace(
        JoiningProcessId="other-job",
        JoiningProcessOriginId="",
        JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.JOB),
    )
    runtime.trigger._get_joining_process_list = AsyncMock(return_value=[runtime.job, other])
    outcome = await runtime.trigger.trigger_job()

    assert not outcome.triggered
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert outcome.reason_code == "manual_candidate_scope_ambiguous"
    assert not runtime.manual_prompts
    assert not runtime.calls


@pytest.mark.asyncio
async def test_completed_public_workflow_releases_task_ownership_for_sequential_child_task(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch)
    first = await runtime.trigger.trigger_select_process_event()
    second = await asyncio.create_task(runtime.trigger.trigger_select_process_event())
    assert first.triggered and second.triggered
    assert runtime.calls.count("SelectJoiningProcess") == 2
    assert runtime.calls.count("StartSelectedJoining") == 0


@pytest.mark.asyncio
async def test_selected_program_acquisition_uses_approved_selection_but_never_start(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch)
    outcome = await runtime.trigger.get_selected_program_evidence()
    assert outcome.triggered
    assert outcome.joining_process_id == "program"
    assert runtime.calls == ["GetSelectedJoiningProgram", "SelectJoiningProcess", "GetSelectedJoiningProgram"]
    assert runtime.calls.count("StartSelectedJoining") == 0


@pytest.mark.asyncio
async def test_existing_selected_program_needs_no_mutation_permission(monkeypatch):
    runtime = _OwnedSequenceRuntime(monkeypatch)
    runtime.selected_program = "program"
    object.__setattr__(runtime.trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ())
    outcome = await runtime.trigger.get_selected_program_evidence()
    assert outcome.triggered
    assert not outcome.mutation_attempted
    assert runtime.calls == ["GetSelectedJoiningProgram"]


@pytest.mark.asyncio
async def test_program_getter_specification_uses_approved_adapter_not_direct_mutator(monkeypatch):
    from specification_tests import test_joining_process as checks

    runtime = _OwnedSequenceRuntime(monkeypatch)
    await checks.test_get_selected_joining_program_returns_program(None, {}, runtime.trigger)
    assert runtime.calls == ["GetSelectedJoiningProgram", "SelectJoiningProcess", "GetSelectedJoiningProgram"]
    assert runtime.calls.count("StartSelectedJoining") == 0


@pytest.mark.asyncio
async def test_counter_callable_specifications_share_one_approved_counter_experiment(monkeypatch):
    from specification_tests import test_joining_process as checks

    runtime = _OwnedSequenceRuntime(monkeypatch)
    await checks.test_increment_counter_callable_if_present(None, {}, None, runtime.trigger)
    await checks.test_increment_counter_with_product_instance_uri(None, {}, None, runtime.trigger)
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 1
    assert runtime.calls.count("StartSelectedJoining") == 0


@pytest.mark.asyncio
async def test_configured_counter_qualification_is_shared_across_consumer_order(monkeypatch):
    from dataclasses import replace

    runtime = _OwnedSequenceRuntime(monkeypatch, size=4)
    profile = runtime.trigger._profile
    runtime.trigger._profile = replace(
        profile,
        cu_execution=replace(
            profile.cu_execution,
            counter_effects=(replace(profile.cu_execution.counter_effects[0], verify_delta=True),),
        ),
    )
    intervention = await runtime.trigger._trigger_intervention()
    method = await runtime.trigger.trigger_counter_method("IncrementJoiningProcessCounter")
    delta = await runtime.trigger.trigger_counter_effect(verify_delta=True)
    assert all(outcome.triggered and outcome.process_settled for outcome in (intervention, method, delta))
    assert all(outcome.pre_trigger_baseline["counter_delta_verified"] for outcome in (intervention, method, delta))
    assert method.evidence_reused and delta.evidence_reused
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 1
    assert runtime.calls.count("StartSelectedJoining") == 3


@pytest.mark.asyncio
async def test_concurrent_adapter_call_cannot_reset_active_start_budget(monkeypatch):
    from helpers.cu_coverage_report import WorkflowEvidenceUnavailable

    runtime = _OwnedSequenceRuntime(monkeypatch, size=9, budget=3)
    started = asyncio.Event()
    release = asyncio.Event()
    original = runtime.call

    async def held_call(*args, **kwargs):
        result = await original(*args, **kwargs)
        if args[1] == "StartSelectedJoining" and not started.is_set():
            started.set()
            await release.wait()
        return result

    monkeypatch.setattr("helpers.method_caller.find_and_call_method", held_call)
    task = asyncio.create_task(runtime.trigger.trigger_counter_effect(verify_delta=True))
    await started.wait()
    try:
        assert runtime.trigger._start_attempts == 1
        with pytest.raises(WorkflowEvidenceUnavailable) as error:
            await runtime.trigger.trigger_counter_effect()
        assert error.value.ijt_properties["ijt_reason_code"] == "concurrent_adapter_execution"
        assert runtime.trigger._start_attempts == 1
    finally:
        release.set()
    outcome = await task
    assert not outcome.triggered
    assert runtime.calls.count("StartSelectedJoining") == 3
    assert runtime.calls.count("IncrementJoiningProcessCounter") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, settled",
    [
        ("BadInvalidArgument", True),
        ("BadUserAccessDenied", True),
        ("BadTimeout", False),
    ],
)
async def test_reset_all_rejection_preserves_known_or_unknown_settlement(status, settled, monkeypatch):
    from asyncua import ua

    trigger, _ = _automatic_counter()
    object.__setattr__(trigger._profile.cu_execution.identifier_workflows, "allow_reset_all", True)
    object.__setattr__(trigger._profile.workflow_execution, "approved_workflows", ("reset_all_identifiers",))
    object.__setattr__(trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ("ResetIdentifiers",))
    trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())

    async def reject(*args, **kwargs):
        kwargs["before_dispatch"]()
        return MethodCallResult(
            success=False,
            rpc_dispatched=True,
            status_code=getattr(ua.StatusCodes, status),
            error=RuntimeError(status),
        )

    monkeypatch.setattr("helpers.method_caller.find_and_call_method", reject)
    outcome = await trigger.reset_all_identifiers()
    assert not outcome.triggered
    assert outcome.execution_outcome == ("failed" if settled else "inconclusive")
    assert (trigger._unfinished_process_outcome("tool") is None) is settled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "remote",
        "invalid",
        "transport",
    ],
)
async def test_negative_counter_discovery_distinguishes_unavailable_evidence_from_transport(error, monkeypatch):
    from helpers.node_discovery import ProductInstanceUriExposureUnavailable

    trigger, _ = _automatic_counter()
    failure = (
        TimeoutError("Real transport timeout")
        if error == "transport"
        else ProductInstanceUriExposureUnavailable(f"exposure_{error}", "Exposure cannot be established")
    )
    discovery = AsyncMock(side_effect=failure)
    monkeypatch.setattr("helpers.node_discovery.read_exposed_product_instance_uris", discovery)
    method = AsyncMock()
    monkeypatch.setattr("helpers.method_caller.find_and_call_method", method)
    if error == "transport":
        with pytest.raises(TimeoutError, match="Real transport"):
            await trigger.trigger_counter_negative("invalid_piu")
    else:
        outcome = await trigger.trigger_counter_negative("invalid_piu")
        assert outcome.execution_outcome == "blocked"
        assert outcome.reason_code == f"exposure_{error}"
        assert not outcome.mutation_attempted
    method.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem",
    [
        "scope",
        "missing_response",
        "transport",
        "permission",
        "discovery",
        "candidate",
        "selection",
        "post_transport",
        "post_invalid",
        "unconfirmed",
    ],
)
async def test_selected_program_route_never_hides_failed_or_unconfirmed_acquisition(problem, monkeypatch):
    from asyncua import ua

    runtime = _OwnedSequenceRuntime(monkeypatch)
    trigger = runtime.trigger
    original = runtime.call
    read_count = 0
    if problem == "scope":
        trigger._get_joining_process_management = AsyncMock(return_value=None)
    elif problem == "permission":
        object.__setattr__(trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ())
    elif problem == "discovery":
        object.__setattr__(trigger._profile.workflow_execution, "allow_discovered_processes", False)
    elif problem == "candidate":
        trigger._get_joining_process_list = AsyncMock(return_value=[runtime.job])

    async def call(*args, **kwargs):
        nonlocal read_count
        method = args[1]
        if method == "SelectJoiningProcess" and problem == "selection":
            kwargs["before_dispatch"]()
            return MethodCallResult(success=False, rpc_dispatched=True, error=TimeoutError("Selection reply lost"))
        result = await original(*args, **kwargs)
        if method == "GetSelectedJoiningProgram":
            read_count += 1
            if problem == "transport" or problem == "post_transport" and read_count > 1:
                return MethodCallResult(success=False, rpc_dispatched=True, error=TimeoutError("Read transport lost"))
            if problem == "missing_response":
                return MethodCallResult(success=False, rpc_dispatched=False, error=LookupError("Method unavailable"))
            if problem == "post_invalid" and read_count > 1:
                return MethodCallResult(
                    success=True, service_good_confirmed=True, output=[None, 0, ua.LocalizedText("")]
                )
            if problem == "unconfirmed" and read_count > 1:
                return MethodCallResult(
                    success=False,
                    service_good_confirmed=True,
                    method_status_code=ua.StatusCodes.Uncertain,
                    output=[None, 1, ua.LocalizedText("Not ready")],
                )
        return result

    monkeypatch.setattr("helpers.method_caller.find_and_call_method", call)
    if problem in {"transport", "post_transport"}:
        with pytest.raises(TimeoutError, match="Read transport"):
            await trigger.get_selected_program_evidence()
    else:
        outcome = await trigger.get_selected_program_evidence()
        assert not outcome.triggered
        if problem == "post_invalid":
            assert outcome.execution_outcome == "failed"
        if problem in {"selection", "unconfirmed"}:
            assert outcome.execution_outcome == "inconclusive"
            assert outcome.mutation_attempted
    assert runtime.calls.count("StartSelectedJoining") == 0
    if problem in {"scope", "missing_response", "transport", "permission", "discovery", "candidate"}:
        assert runtime.calls.count("SelectJoiningProcess") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem", ["target", "start", "timeout", "terminal_race", "identity", "classification", "deadline"]
)
async def test_owned_parent_completion_never_claims_settlement_without_its_required_evidence(problem, monkeypatch):
    trigger, process = _automatic_counter()
    trigger._start_attempts = 1
    trigger._workflow_deadline = None
    if problem == "classification":
        process.JoiningProcessMetaData.Classification = JoiningProcessClassification.OTHER
    if problem == "target":
        trigger._target_context_current = AsyncMock(return_value=False)
    if problem == "deadline":
        trigger._start_attempts = trigger._profile.workflow_execution.max_total_start_invocations
        trigger._workflow_deadline = asyncio.get_running_loop().time()
    trigger._start_selected_joining = AsyncMock(return_value=problem != "start")
    collector = MagicMock()
    collector.capture_pending.return_value = ResultEventCapture()
    collector.collect_progression = AsyncMock(return_value=ResultProgression(classification=4))
    observation = CorrelatedOperationOutcome(timed_out=True)
    if problem == "terminal_race":
        observation = CorrelatedOperationOutcome(operation_confirmed=True, terminal_result=SimpleNamespace())
    elif problem == "identity":
        observation = CorrelatedOperationOutcome(
            operation_confirmed=True, operation_result=SimpleNamespace(ResultMetaData=SimpleNamespace(ResultId=""))
        )
    collector.collect_correlated_operation_outcome = AsyncMock(return_value=observation)
    outcome = await trigger._continue_owned_process(
        collector,
        MagicMock(),
        "tool",
        process,
        trigger._process_list_fingerprint([process]),
        starts_issued=1,
        results_confirmed=1,
    )
    assert not outcome.triggered
    assert not outcome.process_settled
    assert outcome.execution_outcome == "inconclusive"
    if problem in {"target", "classification", "deadline"}:
        trigger._start_selected_joining.assert_not_awaited()
    if problem == "deadline":
        assert collector.collect_progression.call_args.kwargs["timeout_s"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [1, 4])
@pytest.mark.parametrize("after_start", [False, True])
async def test_owned_parent_terminal_arrival_respects_operation_boundaries(state, after_start):
    trigger, process = _automatic_counter()
    trigger._start_attempts = 1
    classification = trigger._process_result_classification(process)
    single = SimpleNamespace(
        ResultMetaData=SimpleNamespace(ResultId="owned-single", Classification=1, IsPartial=False, ResultState=1)
    )
    terminal = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            ResultId="owned-parent",
            Classification=classification,
            IsPartial=False,
            ResultState=state,
        ),
        References=[SimpleNamespace(ResultId="owned-single")],
    )
    completed = ResultProgression(
        classification=classification,
        final_result=terminal if state == 1 else None,
        observed_terminal_result=terminal,
        all_results=(single, terminal),
    )
    collector = MagicMock()
    pending = [ResultProgression(classification=classification)]
    if after_start:
        pending.append(ResultProgression(classification=classification))
    collector.capture_pending.side_effect = [ResultEventCapture()] * len(pending) + [
        ResultEventCapture(all_results=(single, terminal))
    ] * 2
    collector.collect_progression = AsyncMock(side_effect=[*pending, completed, completed])
    collector.collect_correlated_operation_outcome = AsyncMock(
        return_value=CorrelatedOperationOutcome(
            operation_confirmed=True, operation_result=single, terminal_result=terminal
        )
    )
    trigger._target_context_current = AsyncMock(return_value=True)
    trigger._start_selected_joining = AsyncMock(return_value=True)

    outcome = await trigger._continue_owned_process(
        collector,
        MagicMock(),
        "tool",
        process,
        trigger._process_list_fingerprint([process]),
        starts_issued=1,
        results_confirmed=1,
    )

    assert outcome.triggered is (state == 1)
    assert outcome.process_settled
    if state == 4:
        assert outcome.reason_code == "unexpected_terminal_result_state"
    if after_start:
        trigger._start_selected_joining.assert_awaited_once()
        collector.collect_correlated_operation_outcome.assert_awaited_once()
    else:
        trigger._start_selected_joining.assert_not_awaited()
        collector.collect_correlated_operation_outcome.assert_not_called()


@pytest.mark.asyncio
async def test_workflow_interruption_keeps_original_exception_and_run_uncertainty():
    import helpers.target_server_triggers as module

    trigger, _ = _automatic_counter()
    store = module._RUN_SCOPED_EVIDENCE
    with pytest.raises(RuntimeError, match="Original failure"):
        with store.workflow(trigger):
            trigger._dispatch_mutation("StartSelectedJoining", "tool", "job")
            raise RuntimeError("Original failure")
    unresolved = store.unfinished(trigger._profile.target.endpoint, "tool")
    assert unresolved is not None
    assert isinstance(unresolved.skip_reason, str)
    assert "Original failure" in unresolved.skip_reason
    assert store._owners == {}


@pytest.mark.asyncio
async def test_tool_scope_rejects_overlapping_tasks_and_releases_completed_owner():
    store = RunScopedEvidenceStore()
    acquired = asyncio.Event()
    finish = asyncio.Event()

    async def own_scope():
        assert store.claim_scope("tool")
        acquired.set()
        await finish.wait()

    task = asyncio.create_task(own_scope())
    await acquired.wait()
    try:
        assert not store.claim_scope("tool")
        assert store.claim_scope("another-tool")
    finally:
        finish.set()
        await task
    assert store.claim_scope("tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("workflow", ["identifier", "asset", "reset_all"])
async def test_unresolved_joining_blocks_other_mutators_before_any_call(workflow):
    import helpers.target_server_triggers as module

    trigger, _ = _automatic_counter()
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods,
        "allowed_methods",
        ("SendTextIdentifiers", "ResetIdentifiers", "EnableAsset"),
    )
    object.__setattr__(trigger._profile.cu_execution.identifier_workflows, "enabled", True)
    object.__setattr__(trigger._profile.cu_execution.identifier_workflows, "allow_reset_all", True)
    object.__setattr__(
        trigger._profile.workflow_execution,
        "approved_workflows",
        ("text_identifier_round_trip", "reset_all_identifiers"),
    )
    trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
    module._RUN_SCOPED_EVIDENCE.mark_unfinished(
        trigger._profile.target.endpoint,
        "tool",
        TargetServerTriggerOutcome(
            triggered=False, reason_code="connection_lost", skip_reason="Original start uncertainty"
        ),
    )
    with patch("helpers.method_caller.find_and_call_method", new=AsyncMock()) as method:
        if workflow == "identifier":
            outcome = await trigger.run_identifier_round_trip(structured=False)
        elif workflow == "asset":
            outcome = await trigger.trigger_asset_enable_event(True)
        else:
            outcome = await trigger.reset_all_identifiers()
    assert outcome.reason_code == "unfinished_compound_process_state"
    assert "Original start uncertainty" in outcome.skip_reason
    method.assert_not_awaited()


@pytest.mark.asyncio
async def test_delta_route_without_affected_result_source_blocks_before_selection_or_mutation():
    trigger, _ = _automatic_counter()
    outcome = await trigger.trigger_counter_effect(verify_delta=True)
    assert outcome.reason_code == "counter_delta_source_unavailable"
    trigger._select_joining_process.assert_not_awaited()
    trigger._get_joining_process_management.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["permission", "risk", "observer", "identity", "catalog"])
async def test_preparation_requires_authority_observation_and_current_target(missing):
    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.workflow_execution.preparation, "enabled", True)
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ("ResetJoiningProcess",)
    )
    trigger._profile.cu_execution.extension_fields["allow_destructive_methods"] = True
    if missing == "permission":
        object.__setattr__(trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ())
    elif missing == "risk":
        trigger._profile.cu_execution.extension_fields["allow_destructive_methods"] = False
    elif missing == "observer":
        trigger._subscription_client = None
    elif missing == "identity":
        trigger._make_process_identification.return_value = None
    else:
        trigger._get_joining_process_list.return_value = []
    with patch("helpers.method_caller.find_and_call_method", new=AsyncMock()) as method:
        blocked = await trigger._ensure_baseline(
            MagicMock(), "tool", process, trigger._process_list_fingerprint([process])
        )
    assert blocked.execution_outcome == "blocked"
    assert (
        blocked.reason_code
        == {
            "permission": "unsafe_method_not_enabled",
            "risk": "unsafe_method_not_enabled",
            "observer": "preparation_subscription_required",
            "identity": "target_changed",
            "catalog": "target_changed",
        }[missing]
    )
    method.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("observation", ["owned", "foreign", "lost", "wrong_type", "missing"])
async def test_preparation_only_settles_after_owned_lossless_reset_observation(observation):
    import helpers.target_server_triggers as module

    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.workflow_execution.preparation, "enabled", True)
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ("ResetJoiningProcess",)
    )
    trigger._profile.cu_execution.extension_fields["allow_destructive_methods"] = True
    reset = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            Classification=6,
            ResultState=1,
            IsPartial=False,
            InterventionType=6 if observation != "wrong_type" else 2,
            AssociatedEntities=[
                SimpleNamespace(EntityId="tool"),
                SimpleNamespace(EntityId=process.JoiningProcessId if observation != "foreign" else "foreign-process"),
            ],
        )
    )
    capture = ResultEventCapture(
        all_results=() if observation == "missing" else (reset,),
        queue_overflow_count=1 if observation == "lost" else 0,
    )
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)

    async def observe(predicate, timeout):
        assert predicate((reset,)) == (observation not in {"foreign", "wrong_type"})
        return capture

    collector.collect_evidence = AsyncMock(side_effect=observe)

    async def call(*args, **kwargs):
        kwargs["before_dispatch"]()
        return MethodCallResult(success=True, output=[0], rpc_dispatched=True)

    fingerprint = trigger._process_list_fingerprint([process])
    with (
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call)) as method,
    ):
        outcome = await trigger._ensure_baseline(MagicMock(), "tool", process, fingerprint)
        if observation == "owned":
            assert outcome is None
            assert await trigger._ensure_baseline(MagicMock(), "tool", process, fingerprint) is None
            assert module._RUN_SCOPED_EVIDENCE.unfinished(trigger._profile.target.endpoint, "tool") is None
        else:
            assert outcome.reason_code == "mutation_outcome_unknown"
            assert trigger._unfinished_process_outcome("tool") is not None
            assert (
                await trigger._ensure_baseline(MagicMock(), "tool", process, fingerprint)
            ).execution_outcome == "blocked"
    method.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatched", [False, True])
async def test_preparation_failure_survives_adapter_recreation_without_retry(dispatched):
    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.workflow_execution.preparation, "enabled", True)
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ("ResetJoiningProcess",)
    )
    trigger._profile.cu_execution.extension_fields["allow_destructive_methods"] = True
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)

    async def call(*args, **kwargs):
        if dispatched:
            kwargs["before_dispatch"]()
        return MethodCallResult(success=False, error="original reset failure", rpc_dispatched=dispatched)

    fingerprint = trigger._process_list_fingerprint([process])
    with (
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call)) as method,
    ):
        outcome = await trigger._ensure_baseline(MagicMock(), "tool", process, fingerprint)
        assert outcome.mutation_attempted is dispatched
        if dispatched:
            replacement, _ = _automatic_counter()
            replacement._profile = trigger._profile
            blocked = await replacement._ensure_baseline(MagicMock(), "tool", process, fingerprint)
            assert blocked.reason_code == "unfinished_compound_process_state"
            method.assert_awaited_once()
        else:
            assert trigger._unfinished_process_outcome("tool") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, expected", [("invalid_piu", 2), ("unknown_process", 4)])
@pytest.mark.parametrize("response", ["valid", "ijt_rejected_wrong_status", "wrong_status", "lost", "not_dispatched"])
async def test_negative_counter_route_preserves_raw_contract_uncertainty_and_one_shot(kind, expected, response):
    from asyncua import ua

    import helpers.target_server_triggers as module

    trigger, process = _automatic_counter()
    status_by_response = {
        "valid": expected,
        "ijt_rejected_wrong_status": 3,
        "wrong_status": 99,
        "lost": expected,
        "not_dispatched": expected,
    }
    result = MethodCallResult(
        success=False,
        service_good_confirmed=response in {"valid", "ijt_rejected_wrong_status", "wrong_status"},
        method_status_code=ua.StatusCodes.Uncertain,
        output=[status_by_response[response], ua.LocalizedText("Rejected scoped input")],
        rpc_dispatched=response != "not_dispatched",
        error="response lost" if response in {"lost", "not_dispatched"} else "",
    )

    async def call(*args, **kwargs):
        if response != "not_dispatched":
            kwargs["before_dispatch"]()
        return result

    with (
        patch(
            "helpers.node_discovery.read_exposed_product_instance_uris", new=AsyncMock(return_value=frozenset({"tool"}))
        ),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call)) as method,
    ):
        first = await trigger.trigger_counter_negative(kind)
        second = await trigger.trigger_counter_negative(kind)
    assert first.method_call_result is result
    assert (
        first.execution_outcome
        == {
            "valid": "passed",
            "ijt_rejected_wrong_status": "failed",
            "wrong_status": "failed",
            "lost": "inconclusive",
            "not_dispatched": "blocked",
        }[response]
    )
    assert first.triggered is (response == "valid")
    assert second.evidence_reused is (response == "valid")
    assert second.execution_outcome == first.execution_outcome
    assert second.reason_code == first.reason_code
    assert second.method_call_result is result
    assert first.mutation_attempted is (response != "not_dispatched")
    assert (module._RUN_SCOPED_EVIDENCE.unfinished(trigger._profile.target.endpoint, "tool") is not None) == (
        response in {"wrong_status", "lost"}
    )
    if response in {"wrong_status", "lost"}:
        store = module._RUN_SCOPED_EVIDENCE
        retained = store.unfinished(trigger._profile.target.endpoint, "tool")
        assert retained is not None
        assert retained.reason_code == first.reason_code
        assert retained.skip_reason == first.skip_reason
        store.clear()
        resumed = RunScopedEvidenceStore()
        assert resumed.unfinished(trigger._profile.target.endpoint, "tool") is None
    args = method.call_args.args
    assert args[-1].Value == 1
    if kind == "invalid_piu":
        assert args[-3].Value != "tool"
        assert args[-2].Value.JoiningProcessId == process.JoiningProcessId
    else:
        assert args[-3].Value == "tool"
        assert args[-2].Value.JoiningProcessId != process.JoiningProcessId
    method.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["permission", "catalog", "identity", "target", "unfinished"])
async def test_negative_counter_preconditions_block_before_dispatch(missing):
    import helpers.target_server_triggers as module

    trigger, process = _automatic_counter()
    if missing == "permission":
        object.__setattr__(trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ())
    elif missing == "catalog":
        trigger._get_joining_process_list.return_value = []
    elif missing == "identity":
        trigger._make_process_identification.return_value = None
    elif missing == "target":
        trigger._target_context_current = AsyncMock(return_value=False)
    else:
        module._RUN_SCOPED_EVIDENCE.mark_unfinished(
            trigger._profile.target.endpoint,
            "tool",
            TargetServerTriggerOutcome(
                triggered=False, skip_reason="Earlier physical action", reason_code="original-timeout"
            ),
        )
    with (
        patch(
            "helpers.node_discovery.read_exposed_product_instance_uris", new=AsyncMock(return_value=frozenset({"tool"}))
        ),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock()) as method,
    ):
        blocked = await trigger.trigger_counter_negative("unknown_process")
    assert blocked.execution_outcome == "blocked"
    method.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("baseline_kind", ["missing", "lost", "ambiguous", "no_id", "wrong_selector"])
async def test_counter_delta_baseline_preconditions_cannot_mutate(baseline_kind):
    trigger, process = _automatic_counter()
    effect = trigger._profile.cu_execution.counter_effects[0]
    object.__setattr__(effect, "expected_result_classification", "job")
    counter = SimpleNamespace(Name="position", CounterType=17, CounterValue=4)
    baseline = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            ResultId="" if baseline_kind == "no_id" else "baseline",
            ResultCounters=[counter, counter] if baseline_kind == "ambiguous" else [counter],
            AssociatedEntities=[SimpleNamespace(EntityId="tool"), SimpleNamespace(EntityId=process.JoiningProcessId)],
        )
    )
    if baseline_kind == "wrong_selector":
        object.__setattr__(effect, "counter_name", "not-advertised")
    capture = ResultEventCapture(
        all_results=() if baseline_kind == "missing" else (baseline,),
        queue_overflow_count=1 if baseline_kind == "lost" else 0,
    )
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_evidence = AsyncMock(return_value=capture)
    with (
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock()) as method,
    ):
        outcome = await trigger.trigger_counter_effect(verify_delta=True)
    assert outcome.execution_outcome == "blocked"
    assert not outcome.mutation_attempted
    method.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_kind", ["valid", "wrong_delta", "stale", "changed_counter", "unknown_service"])
async def test_counter_delta_route_assesses_real_owned_before_after_evidence(after_kind):
    trigger, process = _automatic_counter()
    effect = trigger._profile.cu_execution.counter_effects[0]
    object.__setattr__(effect, "expected_result_classification", "job")

    def metadata(result_id, classification):
        return SimpleNamespace(
            ResultId=result_id,
            Classification=classification,
            IsPartial=False,
            ResultState=1,
            AssociatedEntities=[SimpleNamespace(EntityId="tool"), SimpleNamespace(EntityId=process.JoiningProcessId)],
        )

    before = SimpleNamespace(ResultMetaData=metadata("before", 4))
    before.ResultMetaData.ResultCounters = [SimpleNamespace(Name="position", CounterType=17, CounterValue=4)]
    intervention = SimpleNamespace(ResultMetaData=metadata("intervention", 6))
    after = SimpleNamespace(
        ResultMetaData=metadata("before" if after_kind == "stale" else "after", 4),
        References=[SimpleNamespace(ResultId="intervention")],
    )
    after.ResultMetaData.ResultCounters = [
        SimpleNamespace(
            Name="foreign" if after_kind == "changed_counter" else "position",
            CounterType=17,
            CounterValue=6 if after_kind == "wrong_delta" else 5,
        )
    ]
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    observations = [
        ResultEventCapture(all_results=(before,)),
        ResultEventCapture(all_results=(intervention, after)),
    ]

    async def collect_evidence(predicate, timeout):
        capture = observations.pop(0)
        assert predicate(capture.all_results) is (after_kind != "stale" or capture.all_results == (before,))
        return capture

    collector.collect_evidence = AsyncMock(side_effect=collect_evidence)
    collector.capture_pending.return_value = ResultEventCapture(all_results=(before,))
    result = MethodCallResult(
        success=True, output=[0], rpc_dispatched=True, service_good_confirmed=after_kind != "unknown_service"
    )

    async def call(*args, **kwargs):
        kwargs["before_dispatch"]()
        return result

    with (
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call)) as method,
    ):
        outcome = await trigger.trigger_counter_effect(verify_delta=True)
    assert (
        outcome.execution_outcome
        == {
            "valid": "passed",
            "wrong_delta": "failed",
            "stale": "inconclusive",
            "changed_counter": "inconclusive",
            "unknown_service": "inconclusive",
        }[after_kind]
    )
    assert outcome.mutation_attempted
    assert outcome.pre_trigger_baseline.get("counter_delta_verified", False) is (after_kind == "valid")
    method.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("original_fails", [False, True])
async def test_asset_cleanup_failure_preserves_original_dispatch_uncertainty(original_fails):
    trigger, _ = _automatic_counter()
    object.__setattr__(trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ("EnableAsset",))
    trigger._profile.cu_execution.extension_fields["allow_disable_asset"] = True

    async def change(piu, enabled):
        trigger._dispatch_mutation("EnableAsset", piu, "")
        if not enabled and original_fails:
            raise RuntimeError("original disable interruption")
        if enabled:
            raise RuntimeError("restore interruption")
        return True

    trigger._set_tool_enabled = AsyncMock(side_effect=change)
    with pytest.raises(RuntimeError, match="original disable" if original_fails else "restore interruption"):
        await trigger.trigger_asset_enable_event(False)
    blocked = trigger._unfinished_process_outcome("tool")
    assert blocked is not None
    if original_fails:
        assert "original disable interruption" in blocked.skip_reason
    assert trigger._set_tool_enabled.await_count == 2


@pytest.mark.asyncio
async def test_asset_restoration_success_requires_observed_enabled_state():
    trigger, _ = _automatic_counter()
    object.__setattr__(trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ("EnableAsset",))

    async def change(piu, enabled):
        trigger._dispatch_mutation("EnableAsset", piu, "")
        return True

    trigger._set_tool_enabled = AsyncMock(side_effect=change)
    trigger._read_tool_enabled = AsyncMock(return_value=False)
    outcome = await trigger.trigger_asset_enable_event(True)
    assert outcome.reason_code == "asset_restoration_unproven"
    assert trigger._unfinished_process_outcome("tool") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("send_fails", [False, True])
async def test_identifier_cleanup_failure_does_not_replace_original_exception(send_fails):
    trigger, _ = _automatic_counter()
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods,
        "allowed_methods",
        ("SendTextIdentifiers", "ResetIdentifiers"),
    )
    object.__setattr__(trigger._profile.cu_execution.identifier_workflows, "enabled", True)
    object.__setattr__(trigger._profile.workflow_execution, "approved_workflows", ("text_identifier_round_trip",))
    trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())

    async def call(*args, **kwargs):
        method = args[1]
        if method == "SendTextIdentifiers":
            kwargs["before_dispatch"]()
            if send_fails:
                raise RuntimeError("original send interruption")
            return MethodCallResult(success=True, output=[0], rpc_dispatched=True)
        if method == "GetIdentifiers":
            return MethodCallResult(success=False, error="read unavailable")
        kwargs["before_dispatch"]()
        raise RuntimeError("cleanup interruption")

    with patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call)) as method:
        with pytest.raises(RuntimeError, match="original send" if send_fails else "cleanup interruption"):
            await trigger.run_identifier_round_trip(structured=False)
    blocked = trigger._unfinished_process_outcome("tool")
    assert blocked is not None
    if send_fails:
        assert "original send interruption" in blocked.skip_reason
    assert len([call for call in method.call_args_list if call.args[1] == "ResetIdentifiers"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatched", [False, True])
async def test_candidate_exception_persists_only_actual_dispatch_and_never_retries(dispatched):
    trigger, process = _automatic_counter()

    async def fail(*args, **kwargs):
        if dispatched:
            trigger._dispatch_mutation("SelectJoiningProcess", "tool", process.JoiningProcessId)
        raise RuntimeError("original scenario interruption")

    trigger._execute_candidate_workflow = AsyncMock(side_effect=fail)
    with pytest.raises(RuntimeError, match="original scenario"):
        await trigger._run_candidate_workflow(MagicMock(), "tool", process, operation_count=1, classification="job")
    blocked = trigger._unfinished_process_outcome("tool")
    assert (blocked is not None) is dispatched
    if dispatched:
        assert "original scenario interruption" in blocked.skip_reason
    trigger._execute_candidate_workflow.assert_awaited_once()


@pytest.mark.asyncio
async def test_preparation_rejection_guard_survives_adapter_and_record_recreation():
    from asyncua import ua

    import helpers.target_server_triggers as module

    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.workflow_execution.preparation, "enabled", True)
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ("ResetJoiningProcess",)
    )
    trigger._profile.cu_execution.extension_fields["allow_destructive_methods"] = True
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)

    async def call(*args, **kwargs):
        kwargs["before_dispatch"]()
        return MethodCallResult(
            success=False,
            rpc_dispatched=True,
            method_status_code=ua.StatusCodes.BadUserAccessDenied,
            status_code=ua.StatusCodes.BadUserAccessDenied,
            error="Explicit server rejection",
        )

    fingerprint = trigger._process_list_fingerprint([process])
    with (
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call)) as method,
    ):
        assert (await trigger._ensure_baseline(MagicMock(), "tool", process, fingerprint)) is not None
        assert module._RUN_SCOPED_EVIDENCE.unfinished(trigger._profile.target.endpoint, "tool") is None
        trigger._preparation_failures.clear()
        second = await trigger._ensure_baseline(MagicMock(), "tool", process, fingerprint)
    assert second.reason_code == "preparation_retry_prohibited"
    method.assert_awaited_once()


@pytest.mark.asyncio
async def test_mutation_dispatch_rejects_another_task_even_with_same_client_store():
    trigger, process = _automatic_counter()
    import helpers.target_server_triggers as module

    finish = asyncio.Event()
    acquired = asyncio.Event()

    async def owner():
        assert module._RUN_SCOPED_EVIDENCE.claim_scope("tool")
        acquired.set()
        await finish.wait()

    task = asyncio.create_task(owner())
    await acquired.wait()
    try:
        with pytest.raises(RuntimeError, match="No RPC"):
            trigger._dispatch_mutation("SelectJoiningProcess", "tool", process.JoiningProcessId)
        blocked = trigger._claim_controlled_scope("tool")
        assert blocked.reason_code == "concurrent_scope_execution"
        assert await trigger._ensure_tool_enabled("tool") is False
    finally:
        finish.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome_kind", ["owned", "missing", "loss", "rejected", "before_dispatch_error", "after_dispatch_error"]
)
async def test_legacy_intervention_preserves_dispatch_observation_and_original_failure(outcome_kind):
    from asyncua import ua

    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.cu_execution, "counter_effects", ())
    object.__setattr__(trigger._profile.selection.joining_process, "policy", "exact_match")
    object.__setattr__(trigger._profile.selection.joining_process, "joining_process_id", process.JoiningProcessId)
    trigger._choose_joining_process = MagicMock(return_value=process)
    intervention = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            ResultId="intervention",
            Classification=6,
            IsPartial=False,
            ResultState=1,
            AssociatedEntities=[SimpleNamespace(EntityId="tool"), SimpleNamespace(EntityId=process.JoiningProcessId)],
        )
    )
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_evidence = AsyncMock(
        return_value=ResultEventCapture(
            all_results=() if outcome_kind == "missing" else (intervention,),
            queue_overflow_count=1 if outcome_kind == "loss" else 0,
        )
    )

    async def call(*args, **kwargs):
        if outcome_kind == "before_dispatch_error":
            raise RuntimeError("interruption before dispatch")
        kwargs["before_dispatch"]()
        if outcome_kind == "after_dispatch_error":
            raise RuntimeError("original call interruption")
        return MethodCallResult(
            success=outcome_kind != "rejected",
            output=[0],
            rpc_dispatched=True,
            status_code=ua.StatusCodes.BadUserAccessDenied if outcome_kind == "rejected" else None,
            error="Explicit access rejection" if outcome_kind == "rejected" else "",
        )

    with (
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call)) as method,
    ):
        if outcome_kind.endswith("error"):
            with pytest.raises(RuntimeError, match="interruption"):
                await trigger._trigger_intervention()
            assert (trigger._unfinished_process_outcome("tool") is not None) is (outcome_kind == "after_dispatch_error")
        else:
            outcome = await trigger._trigger_intervention()
            assert outcome.triggered is (outcome_kind == "owned")
            assert outcome.execution_outcome == (
                "passed" if outcome_kind == "owned" else "failed" if outcome_kind == "rejected" else "inconclusive"
            )
            assert (trigger._unfinished_process_outcome("tool") is not None) is (outcome_kind != "rejected")
    method.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_server_epoch_observation_disables_reuse_without_touching_controller(isolate_counter_run):
    trigger, _ = _automatic_counter()
    trigger._client.read_values = AsyncMock(side_effect=TimeoutError("metadata unavailable"))
    assert await isolate_counter_run(trigger) is None
    trigger._select_joining_process.assert_not_awaited()


@pytest.mark.asyncio
async def test_negative_counter_retry_never_reuses_a_success_after_server_restart():
    import helpers.target_server_triggers as module

    trigger, process = _automatic_counter()
    key = (trigger._profile.target.endpoint, "tool", trigger._profile.source_path, "negative:unknown_process")
    module._COUNTER_ATTEMPTS[key] = TargetServerTriggerOutcome(
        triggered=True,
        joining_process_id=process.JoiningProcessId,
        pre_trigger_baseline={"observed_server_epoch": ("previous-server-epoch",)},
    )
    outcome = await trigger.trigger_counter_negative("unknown_process")
    assert outcome.reason_code == "mutation_retry_prohibited"
    assert not outcome.triggered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem", ["unbound_process", "budget_exhausted", "rejected_selection", "uncertain_selection"]
)
async def test_candidate_admission_or_selection_failure_never_starts(problem):
    trigger, process = _automatic_counter()
    trigger._start_selected_joining = AsyncMock()
    if problem == "unbound_process":
        process.JoiningProcessMetaData.Classification = JoiningProcessClassification.OTHER
    elif problem == "budget_exhausted":
        trigger._start_attempts = trigger._profile.workflow_execution.max_total_start_invocations
    else:

        async def select(*args, **kwargs):
            if problem == "uncertain_selection":
                trigger._dispatch_mutation("SelectJoiningProcess", "tool", process.JoiningProcessId)
            return False

        trigger._select_joining_process = AsyncMock(side_effect=select)
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    with patch("helpers.result_collector.ResultCollector", return_value=collector):
        outcome = await trigger._execute_candidate_workflow(
            MagicMock(), "tool", process, operation_count=1, classification="job"
        )
    assert not outcome.triggered
    assert outcome.execution_outcome == ("inconclusive" if problem == "uncertain_selection" else "blocked")
    trigger._start_selected_joining.assert_not_awaited()


@pytest.mark.asyncio
async def test_unbound_tool_cannot_start():
    trigger, process = _automatic_counter()
    outcome = await trigger._ensure_baseline(MagicMock(), "", process, ())
    assert outcome.reason_code == "tool_identity_unbound"
    trigger._select_joining_process.assert_not_awaited()


@pytest.mark.asyncio
async def test_preparation_rejection_is_not_retried_in_same_run():
    from asyncua import ua

    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.workflow_execution.preparation, "enabled", True)
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ("ResetJoiningProcess",)
    )
    trigger._profile.cu_execution.extension_fields["allow_destructive_methods"] = True
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)

    async def reject(*args, **kwargs):
        kwargs["before_dispatch"]()
        return MethodCallResult(
            success=False,
            rpc_dispatched=True,
            status_code=ua.StatusCodes.BadUserAccessDenied,
            error="Original preparation rejection",
        )

    fingerprint = trigger._process_list_fingerprint([process])
    with (
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=reject)) as method,
    ):
        first = await trigger._ensure_baseline(MagicMock(), "tool", process, fingerprint)
        second = await trigger._ensure_baseline(MagicMock(), "tool", process, fingerprint)
    assert second is first
    assert "Original preparation rejection" in second.skip_reason
    method.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["failed_attempt", "evicted_capture", "delta_unverified"])
async def test_counter_cached_attempt_races_cannot_authorize_additional_mutation(race):
    from dataclasses import asdict

    import helpers.target_server_triggers as module

    trigger, process = _automatic_counter()
    trigger._subscription_client = None
    effect = trigger._profile.cu_execution.counter_effects[0]
    object.__setattr__(effect, "expected_result_classification", "job")
    selection = trigger._profile.selection.joining_process
    epoch = await trigger._read_observed_server_epoch()
    key = (trigger._profile.target.endpoint, "tool", trigger._profile.source_path, 0)
    module._COUNTER_ATTEMPTS[key] = TargetServerTriggerOutcome(
        triggered=True,
        joining_process_id=process.JoiningProcessId,
        pre_trigger_baseline={
            "observed_server_epoch": epoch,
            "catalog_fingerprint": trigger._process_list_fingerprint([process]),
            "selection_names": [],
            "counter_config": asdict(effect),
            "selection_config": asdict(selection),
        },
    )

    async def discover(*args):
        if race == "failed_attempt":
            module._COUNTER_ATTEMPTS[key] = TargetServerTriggerOutcome(
                triggered=False,
                mutation_attempted=True,
                reason_code="original-failure",
                execution_outcome="inconclusive",
                skip_reason="Prior attempt ended while catalog was read",
            )
        elif race == "evicted_capture":
            module._COUNTER_ATTEMPTS.pop(key, None)
        return [process]

    trigger._get_joining_process_list = AsyncMock(side_effect=discover)
    with patch("helpers.method_caller.find_and_call_method", new=AsyncMock()) as method:
        outcome = await trigger.trigger_counter_effect(verify_delta=race == "delta_unverified")
    assert not outcome.triggered
    assert (
        outcome.reason_code
        == {
            "failed_attempt": "original-failure",
            "evicted_capture": "counter_subscription_required",
            "delta_unverified": "counter_delta_baseline_unavailable",
        }[race]
    )
    trigger._select_joining_process.assert_not_awaited()
    method.assert_not_awaited()


@pytest.mark.asyncio
async def test_negative_counter_without_effect_configuration_keeps_structural_rejection_and_clean_scope():
    from asyncua import ua

    trigger, _ = _automatic_counter()
    object.__setattr__(trigger._profile.cu_execution, "counter_effects", ())

    async def reject(*args, **kwargs):
        kwargs["before_dispatch"]()
        return MethodCallResult(
            success=False,
            service_good_confirmed=True,
            rpc_dispatched=True,
            status_code=ua.StatusCodes.BadInvalidArgument,
            method_status_code=ua.StatusCodes.BadInvalidArgument,
            error="Structural rejection",
        )

    with (
        patch(
            "helpers.node_discovery.read_exposed_product_instance_uris", new=AsyncMock(return_value=frozenset({"tool"}))
        ),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=reject)) as method,
    ):
        outcome = await trigger.trigger_counter_negative("unknown_process")
    assert outcome.execution_outcome == "failed"
    assert outcome.reason_code == "counter_negative_contract_failed"
    assert trigger._unfinished_process_outcome("tool") is None
    method.assert_awaited_once()


@pytest.mark.asyncio
async def test_exact_selector_cannot_choose_between_duplicate_advertised_process_ids():
    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.selection.joining_process, "policy", "exact_match")
    object.__setattr__(trigger._profile.selection.joining_process, "joining_process_id", process.JoiningProcessId)
    assert trigger._choose_joining_processes([process, process], "job") == []
    trigger._select_joining_process.assert_not_awaited()


@pytest.mark.asyncio
async def test_select_event_does_not_bypass_missing_method_permission():
    trigger, _ = _automatic_counter()
    object.__setattr__(trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ())
    outcome = await trigger.trigger_select_process_event()
    assert not outcome.triggered
    assert "not authorized" in outcome.skip_reason
    trigger._get_joining_process_management.assert_not_awaited()


@pytest.mark.asyncio
async def test_selection_checks_unfinished_scope_before_rpc():
    import helpers.target_server_triggers as module

    trigger, process = _automatic_counter()
    module._RUN_SCOPED_EVIDENCE.mark_unfinished(
        trigger._profile.target.endpoint,
        "tool",
        TargetServerTriggerOutcome(triggered=False, reason_code="prior-start", skip_reason="Original unresolved start"),
    )
    with patch("helpers.method_caller.find_and_call_method", new=AsyncMock()) as method:
        selected = await StartSelectedJoiningResultTrigger._select_joining_process(
            trigger, MagicMock(), process, "tool"
        )
    assert not selected
    assert "Original unresolved start" in trigger._last_method_failure
    method.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_unknown", [False, True])
async def test_rejected_start_cannot_erase_preceding_accepted_start_uncertainty(prior_unknown):
    from asyncua import ua

    import helpers.target_server_triggers as module

    trigger, process = _automatic_counter()
    previous = TargetServerTriggerOutcome(
        triggered=False,
        reason_code="prior-start",
        skip_reason="Original accepted start uncertainty",
    )
    if prior_unknown:
        module._RUN_SCOPED_EVIDENCE.mark_unfinished(trigger._profile.target.endpoint, "tool", previous)

    async def reject(*args, **kwargs):
        kwargs["before_dispatch"]()
        return MethodCallResult(
            success=False,
            rpc_dispatched=True,
            status_code=ua.StatusCodes.BadUserAccessDenied,
            error="New start explicitly rejected",
        )

    with patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=reject)) as method:
        assert not await trigger._start_selected_joining(MagicMock(), "tool", False)
    retained = module._RUN_SCOPED_EVIDENCE.unfinished(trigger._profile.target.endpoint, "tool")
    assert retained is (previous if prior_unknown else None)
    assert trigger._start_attempts == 1
    method.assert_awaited_once()


@pytest.mark.asyncio
async def test_intervention_counter_route_cannot_bypass_its_method_authorization():
    trigger, _ = _automatic_counter()
    object.__setattr__(trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ())
    outcome = await trigger._trigger_intervention()
    assert not outcome.triggered
    assert outcome.method == "IncrementJoiningProcessCounter"
    trigger._get_joining_process_management.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["observer", "settled_scope"])
async def test_legacy_intervention_admission_requires_observer_and_reconciled_scope(missing):
    import helpers.target_server_triggers as module

    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.cu_execution, "counter_effects", ())
    object.__setattr__(trigger._profile.selection.joining_process, "policy", "exact_match")
    object.__setattr__(trigger._profile.selection.joining_process, "joining_process_id", process.JoiningProcessId)
    if missing == "observer":
        trigger._subscription_client = None
    else:
        module._RUN_SCOPED_EVIDENCE.mark_unfinished(
            trigger._profile.target.endpoint,
            "tool",
            TargetServerTriggerOutcome(triggered=False, reason_code="original", skip_reason="Unsettled prior action"),
        )
    with patch("helpers.method_caller.find_and_call_method", new=AsyncMock()) as method:
        outcome = await trigger._trigger_intervention()
    assert not outcome.triggered
    assert outcome.execution_outcome == "blocked"
    method.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("workflow", ["abort", "reset"])
@pytest.mark.parametrize("missing", ["batch_identity", "observer_after_selection"])
async def test_abort_reset_recheck_fallback_identity_and_observer_before_start(workflow, missing):
    trigger, process = _automatic_counter()
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods,
        "allowed_methods",
        ("SelectJoiningProcess", "StartSelectedJoining", "AbortJoiningProcess", "ResetJoiningProcess"),
    )
    object.__setattr__(
        trigger._profile.workflow_execution,
        "approved_workflows",
        ("remote_abort_job", "remote_reset_job"),
    )
    trigger._profile.cu_execution.extension_fields["allow_destructive_methods"] = True
    trigger._start_selected_joining = AsyncMock()
    if missing == "batch_identity":
        process.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM
        batch_selector = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {"joining_process": {"policy": "exact_match"}},
            }
        ).selection.joining_process
        trigger._profile.selection.joining_processes["batch"] = batch_selector
    else:

        async def select(*args, **kwargs):
            trigger._subscription_client = None
            return True

        trigger._select_joining_process = AsyncMock(side_effect=select)
    with patch("helpers.method_caller.find_and_call_method", new=AsyncMock()) as method:
        outcome = await getattr(trigger, f"_run_{workflow}_workflow")()
    assert not outcome.triggered
    trigger._start_selected_joining.assert_not_awaited()
    method.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("workflow", ["abort", "reset"])
async def test_abort_reset_fallback_rechecks_manifest_authority_after_catalog_read(workflow, tmp_path, monkeypatch):
    from dataclasses import replace

    from helpers.sut_manifest import manifest_file_sha256

    trigger, process = _automatic_counter()
    path = tmp_path / "reviewed-manifest.yaml"
    path.write_bytes(b"reviewed manifest")
    trigger._profile = replace(trigger._profile, source_path=str(path))
    monkeypatch.setenv("OPCUA_TARGET_MANIFEST_SHA256", manifest_file_sha256(path))
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods,
        "allowed_methods",
        ("SelectJoiningProcess", "StartSelectedJoining", "AbortJoiningProcess", "ResetJoiningProcess"),
    )
    process.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM

    async def discover(*args):
        path.write_bytes(b"owner changed manifest during discovery")
        return [process]

    trigger._get_joining_process_list = AsyncMock(side_effect=discover)
    trigger._start_selected_joining = AsyncMock()
    with patch("helpers.method_caller.find_and_call_method", new=AsyncMock()) as method:
        outcome = await getattr(trigger, f"_run_{workflow}_workflow")()
    assert not outcome.triggered
    assert outcome.reason_code == "manifest_changed"
    trigger._select_joining_process.assert_not_awaited()
    trigger._start_selected_joining.assert_not_awaited()
    method.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_candidate_is_actuated_if_total_budget_was_consumed_during_discovery():
    trigger, process = _automatic_counter()
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods,
        "allowed_methods",
        ("SelectJoiningProcess", "StartSelectedJoining"),
    )

    def allocated_candidates(*args, **kwargs):
        trigger._start_attempts = trigger._profile.workflow_execution.max_total_start_invocations
        return [process]

    trigger._choose_joining_processes = MagicMock(side_effect=allocated_candidates)
    trigger._start_selected_joining = AsyncMock()
    outcome = await trigger._run_workflow(1, classification="job")
    assert not outcome.triggered
    assert outcome.reason_code == "start_budget_exhausted"
    trigger._select_joining_process.assert_not_awaited()
    trigger._start_selected_joining.assert_not_awaited()


def test_mutation_scope_cannot_be_claimed_without_task_owner():
    store = RunScopedEvidenceStore()
    with patch("helpers.target_server_triggers.asyncio.current_task", return_value=None):
        with pytest.raises(RuntimeError, match="task owner"):
            store.claim_scope("tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("rejection", [False, True])
async def test_enable_precondition_failure_preserves_uncertainty_or_definite_rejection(rejection):
    from asyncua import ua

    trigger, _ = _automatic_counter()
    trigger._read_tool_enabled = AsyncMock(return_value=False)

    async def enable(piu):
        trigger._dispatch_mutation("EnableAsset", piu, "")
        trigger._last_method_result = MethodCallResult(
            success=False,
            rpc_dispatched=True,
            error="enable response",
            status_code=ua.StatusCodes.BadUserAccessDenied if rejection else None,
        )
        return False

    trigger._enable_tool = AsyncMock(side_effect=enable)
    assert await trigger._ensure_tool_enabled("tool") is False
    assert (trigger._unfinished_process_outcome("tool") is None) is rejection
    trigger._enable_tool.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError("selection response lost"), RuntimeError("subscription failed")])
async def test_wrapper_retains_selection_mutation_even_before_any_start(error):
    trigger, process = _automatic_counter()

    async def interrupted(*args, **kwargs):
        trigger._dispatch_mutation("SelectJoiningProcess", "tool", process.JoiningProcessId)
        raise error

    trigger._run_workflow = AsyncMock(side_effect=interrupted)
    outcome = await trigger._trigger_operations(1)
    assert trigger._start_attempts == 0
    assert outcome.mutation_attempted
    assert outcome.execution_outcome == "inconclusive"
    assert trigger._unfinished_process_outcome("tool") is not None
    trigger._run_workflow.assert_awaited_once()


@pytest.mark.asyncio
async def test_server_epoch_uses_observed_identity_and_start_time(isolate_counter_run):
    from datetime import datetime, timezone

    trigger, _ = _automatic_counter()
    started = datetime(2026, 1, 1, tzinfo=timezone.utc)
    trigger._client.read_values = AsyncMock(
        return_value=[["urn:actual-server"], started, "actual-version", "actual-build", ["urn:namespace"]]
    )
    epoch = await isolate_counter_run(trigger)
    assert epoch == ("urn:actual-server", started.isoformat(), "actual-version", "actual-build", "urn:namespace")
    trigger._client.read_values.return_value = [[], started, "actual-version", "actual-build", ["urn:namespace"]]
    assert await isolate_counter_run(trigger) is None


@pytest.mark.asyncio
async def test_asset_restoration_does_not_clear_unsettled_disable():
    trigger, _ = _automatic_counter()
    object.__setattr__(trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ("EnableAsset",))
    trigger._profile.cu_execution.extension_fields["allow_disable_asset"] = True
    calls = [
        MethodCallResult(success=False, rpc_dispatched=True, error="reply lost"),
        MethodCallResult(success=True, rpc_dispatched=True),
    ]

    async def set_enabled(piu, enabled):
        trigger._dispatch_mutation("EnableAsset", piu, "")
        result = calls.pop(0)
        trigger._last_method_result = result
        return trigger._method_succeeded("EnableAsset", result)

    trigger._set_tool_enabled = AsyncMock(side_effect=set_enabled)
    trigger._read_tool_enabled = AsyncMock(return_value=True)
    outcome = await trigger.trigger_asset_enable_event(False)
    assert outcome.reason_code == "asset_restoration_unproven"
    assert trigger._unfinished_process_outcome("tool") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("start_limit", [1, 3, 7])
@pytest.mark.parametrize("deadline_exhausted", [False, True])
async def test_last_authorized_start_retains_terminal_observation_without_more_actions(start_limit, deadline_exhausted):
    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.workflow_execution, "max_start_invocations", start_limit)
    object.__setattr__(trigger._profile.workflow_execution, "max_total_start_invocations", start_limit)
    object.__setattr__(
        trigger._profile.workflow_execution, "max_start_invocations_by_result_classification", {"job": start_limit}
    )
    actions = []

    async def settle_selection():
        actions.append("settled")

    async def start_selected(*args, **kwargs):
        actions.append("started")
        return True

    trigger._wait_for_process_selection_settle = AsyncMock(side_effect=settle_selection)
    trigger._start_selected_joining = AsyncMock(side_effect=start_selected)
    if deadline_exhausted:
        trigger._workflow_deadline = asyncio.get_running_loop().time()
    terminal = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            Classification=ResultClassification.JOB_RESULT,
            IsPartial=False,
            ResultState=1,
            AssociatedEntities=[
                SimpleNamespace(EntityId="tool", EntityOriginId=""),
                SimpleNamespace(EntityId=process.JoiningProcessId, EntityOriginId="origin"),
            ],
        )
    )
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_pending_terminal.return_value = None
    collector.collect_correlated_operation_outcome = AsyncMock(
        return_value=CorrelatedOperationOutcome(operation_confirmed=True)
    )
    collector.collect_progression = AsyncMock(
        return_value=ResultProgression(
            classification=ResultClassification.JOB_RESULT,
            final_result=terminal,
            all_results=(terminal,),
        )
    )
    with patch("helpers.result_collector.ResultCollector", return_value=collector):
        outcome = await trigger._run_candidate_workflow(
            MagicMock(), "tool", process, operation_count=start_limit, classification="job"
        )
    assert outcome.triggered
    assert trigger._start_selected_joining.await_count == start_limit
    trigger._wait_for_process_selection_settle.assert_awaited_once()
    assert actions[0] == "settled"
    if not deadline_exhausted:
        assert actions[1] == "started"
    assert collector.collect_progression.call_args.kwargs["timeout_s"] == (
        0.0 if deadline_exhausted else trigger.active_result_timeout_s
    )
    assert collector.collect_progression.call_args.kwargs["predicate"](terminal)
    assert trigger._unfinished_process_outcome("tool") is None


@pytest.mark.asyncio
async def test_counter_interruption_keeps_first_cause_and_blocks_other_physical_workflows():
    trigger, _ = _automatic_counter()
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)

    async def interrupted_call(*args, **kwargs):
        kwargs["before_dispatch"]()
        raise RuntimeError("observation lost")

    with (
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=interrupted_call)) as method,
    ):
        with pytest.raises(RuntimeError, match="observation lost"):
            await trigger.trigger_counter_effect()
        repeated = await trigger.trigger_counter_effect()
    assert repeated.reason_code == "mutation_outcome_unknown"
    assert "observation lost" in repeated.skip_reason
    assert "observation lost" in trigger._unfinished_process_outcome("tool").skip_reason
    method.assert_awaited_once()


@pytest.mark.asyncio
async def test_child_completion_never_stops_parent_and_only_reference_related_evidence_is_reused():
    from helpers.result_collector import ResultCollector

    trigger, process = _automatic_counter()
    trigger._start_selected_joining = AsyncMock(return_value=True)

    def envelope(result_id, classification, process_id, references=()):
        return SimpleNamespace(
            ResultMetaData=SimpleNamespace(
                ResultId=result_id,
                Classification=classification,
                IsPartial=False,
                ResultState=1,
                AssociatedEntities=[
                    SimpleNamespace(EntityId="tool", EntityOriginId=""),
                    SimpleNamespace(EntityId=process_id, EntityOriginId="origin"),
                ],
            ),
            References=[SimpleNamespace(ResultId=value) for value in references],
            ResultContent=[],
        )

    single = envelope("single", 1, "child-program")
    second_single = envelope("second-single", 1, "child-program")
    final_single = envelope("final-single", 1, "child-program")
    batch = envelope("batch", 3, "child-batch", ("single", "second-single", "final-single"))
    unrelated = envelope("unrelated", 3, "another-batch")
    parent = envelope("job", 4, process.JoiningProcessId, ("batch",))
    parent_progression = ResultProgression(
        classification=4,
        final_result=parent,
        all_results=(single, second_single, final_single, batch, unrelated, parent),
    )
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_pending_terminal.return_value = None
    collector.collect_correlated_operation_outcome = AsyncMock(
        side_effect=[
            CorrelatedOperationOutcome(operation_confirmed=True, operation_result=single),
            CorrelatedOperationOutcome(operation_confirmed=True, operation_result=second_single),
            CorrelatedOperationOutcome(operation_confirmed=True, operation_result=final_single, terminal_result=parent),
        ]
    )
    collector.collect_progression = AsyncMock(return_value=parent_progression)
    with patch("helpers.result_collector.ResultCollector", return_value=collector) as factory:
        factory.progression_from_capture.side_effect = ResultCollector.progression_from_capture
        factory.related_capture.side_effect = ResultCollector.related_capture
        outcome = await trigger._run_candidate_workflow(
            MagicMock(),
            "tool",
            process,
            operation_count=1,
            classification="batch",
        )
    assert outcome.triggered
    assert outcome.starts_issued == 3
    assert outcome.result_progression.final_result is batch
    assert unrelated not in outcome.result_progression.all_results
    assert all(
        call.kwargs["requested_result_classification"] == ResultClassification.JOB_RESULT
        for call in collector.collect_correlated_operation_outcome.call_args_list
    )
    assert not trigger._result_matches_context(batch, "tool", process.JoiningProcessId, "origin")
    reused = await trigger.get_reusable_progression(ResultClassification.BATCH_RESULT, 1)
    assert reused.final_result is batch
    assert unrelated not in reused.all_results


@pytest.mark.asyncio
async def test_late_parent_terminal_cannot_settle_an_additional_accepted_start():
    trigger, process = _automatic_counter()
    trigger._start_selected_joining = AsyncMock(return_value=True)
    terminal = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            Classification=ResultClassification.JOB_RESULT, IsPartial=False, ResultState=1, ResultId="parent"
        )
    )
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_pending_terminal.return_value = None
    collector.collect_correlated_operation_outcome = AsyncMock(
        side_effect=[
            CorrelatedOperationOutcome(operation_confirmed=True, operation_result=SimpleNamespace()),
            CorrelatedOperationOutcome(operation_confirmed=True, terminal_result=terminal),
        ]
    )
    collector.collect_progression = AsyncMock(
        return_value=ResultProgression(classification=4, final_result=terminal, all_results=(terminal,))
    )
    with patch("helpers.result_collector.ResultCollector", return_value=collector):
        outcome = await trigger._run_candidate_workflow(
            MagicMock(), "tool", process, operation_count=1, classification="job"
        )
    assert not outcome.triggered
    assert outcome.reason_code == "accepted_start_settlement_unproven"
    assert outcome.starts_issued == 2
    assert outcome.results_confirmed == 1
    assert trigger._unfinished_process_outcome("tool") is not None
    assert trigger._start_selected_joining.await_count == 2


@pytest.mark.asyncio
async def test_new_run_does_not_inherit_prior_uncertainty_or_touch_legacy_files(tmp_path, monkeypatch):
    import helpers.target_server_triggers as module

    directory = tmp_path / ".process-state"
    directory.mkdir()
    original = directory / "legacy.json"
    original.write_text('{"tool_piu":"tool","unfinished":true,"cause":"operation_evidence_timeout"}', encoding="utf-8")
    monkeypatch.setenv("IJT_PROCESS_STATE_DIRECTORY", str(directory))
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    trigger, process = _automatic_counter()
    store = module._RUN_SCOPED_EVIDENCE
    fingerprint = trigger._process_list_fingerprint([process])
    assert await trigger._ensure_baseline(MagicMock(), "tool", process, fingerprint) is None
    store.mark_unfinished(
        trigger._profile.target.endpoint,
        "tool",
        TargetServerTriggerOutcome(
            triggered=False,
            method="StartSelectedJoining",
            product_instance_uri="tool",
            joining_process_id=process.JoiningProcessId,
            mutation_attempted=True,
            execution_outcome="inconclusive",
            reason_code="operation_evidence_timeout",
            skip_reason="Original timeout",
        ),
    )
    blocked = await trigger._ensure_baseline(MagicMock(), "tool", process, fingerprint)
    assert blocked is not None
    assert blocked.reason_code == "unfinished_compound_process_state"
    assert "Original timeout" in blocked.skip_reason
    replacement = RunScopedEvidenceStore()
    monkeypatch.setattr(module, "_RUN_SCOPED_EVIDENCE", replacement)
    fresh, fresh_process = _automatic_counter()
    assert (
        await fresh._ensure_baseline(
            MagicMock(), "tool", fresh_process, fresh._process_list_fingerprint([fresh_process])
        )
        is None
    )
    assert store.unfinished(trigger._profile.target.endpoint, "tool") is not None
    assert before == {path.name: path.read_bytes() for path in directory.iterdir()}


@pytest.mark.asyncio
async def test_unfinished_scenario_blocks_reconnected_adapter_before_selection_and_keeps_cause():
    trigger, process = _automatic_counter()
    trigger._start_selected_joining = AsyncMock(return_value=True)
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_pending_terminal.return_value = None
    collector.collect_correlated_operation_outcome = AsyncMock(
        return_value=CorrelatedOperationOutcome(operation_confirmed=True)
    )
    collector.collect_progression = AsyncMock(
        return_value=ResultProgression(classification=ResultClassification.JOB_RESULT, timed_out=True)
    )
    with patch("helpers.result_collector.ResultCollector", return_value=collector):
        first = await trigger._run_candidate_workflow(
            MagicMock(), "tool", process, operation_count=1, classification="job"
        )
    assert first.reason_code == "result_evidence_incomplete"
    assert first.mutation_attempted
    reconnected, new_process = _automatic_counter()
    reconnected._start_selected_joining = AsyncMock()
    second = await reconnected._run_candidate_workflow(
        MagicMock(), "tool", new_process, operation_count=1, classification="job"
    )
    assert second.reason_code == "unfinished_compound_process_state"
    assert first.reason_code in second.skip_reason
    reconnected._select_joining_process.assert_not_awaited()
    reconnected._start_selected_joining.assert_not_awaited()
    counter = await reconnected.trigger_counter_effect()
    assert counter.reason_code == "unfinished_compound_process_state"


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["valid", "unavailable", "wrong_id", "bad_shape", "not_found"])
async def test_parent_result_reader_uses_exact_id_without_mutating_controller(response):
    from helpers.namespaces import BN

    trigger, _ = _automatic_counter()
    trigger._client.get_namespace_index = AsyncMock(return_value=6)
    result = SimpleNamespace(
        ResultMetaData=SimpleNamespace(ResultId="parent" if response != "wrong_id" else "foreign", Classification=4)
    )
    reply = MethodCallResult(
        success=response != "unavailable",
        output=[None, result, 1 if response == "not_found" else 0] if response != "bad_shape" else [],
        error=LookupError("Method unavailable") if response == "unavailable" else None,
    )
    with (
        patch("helpers.node_discovery.find_child_by_browse_name", new=AsyncMock(return_value=MagicMock())),
        patch("helpers.method_caller.find_and_call_method", new=AsyncMock(return_value=reply)) as call,
    ):
        if response in {"wrong_id", "bad_shape"}:
            with pytest.raises(ValueError):
                await trigger._read_parent_result("parent")
        else:
            assert await trigger._read_parent_result("parent") is (result if response == "valid" else None)
    assert call.await_count == 1
    assert call.call_args.args[1] == BN.GET_RESULT_BY_ID
    assert call.call_args.args[3].Value == "parent"
    assert trigger._start_attempts == 0
    assert trigger._unfinished_process_outcome("tool") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("child_captured", [True, False])
async def test_simulator_job_consumer_requires_completed_mixed_domain_child(child_captured):
    from helpers.cu_coverage_report import WorkflowEvidenceUnavailable
    from helpers.result_collector import ResultCollector, ResultEventCapture
    from specification_tests import test_consolidated_results as spec

    job = SimpleNamespace(
        ResultMetaData=SimpleNamespace(ResultId="job", Classification=4, IsPartial=False, ResultState=1),
        References=[SimpleNamespace(ResultId="quality")],
        ResultContent=[],
    )
    quality = SimpleNamespace(
        ResultMetaData=SimpleNamespace(ResultId="quality", IsPartial=False, ResultState=1), ResultContent=[]
    )
    capture = ResultEventCapture(all_results=(quality, job) if child_captured else (job,))
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_progression = AsyncMock(
        side_effect=lambda classification, **options: ResultCollector.progression_from_capture(
            capture, classification, **options
        )
    )
    trigger = SimpleNamespace(
        is_simulator=True, trigger_job=AsyncMock(return_value=TargetServerTriggerOutcome(triggered=True))
    )

    with patch.object(spec, "ResultCollector", return_value=collector):
        if child_captured:
            assert await spec._get_job(MagicMock(), trigger, {}) is job
        else:
            with pytest.raises(WorkflowEvidenceUnavailable):
                await spec._get_job(MagicMock(), trigger, {})
    trigger.trigger_job.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["_get_combined", "_get_partial", "_get_job"])
@pytest.mark.parametrize("reason_code", ["operation_evidence_timeout", ""])
async def test_every_consolidated_consumer_preserves_failed_workflow(consumer, reason_code):
    from helpers.cu_coverage_report import WorkflowEvidenceUnavailable
    from specification_tests import test_consolidated_results as spec

    trigger = SimpleNamespace(
        owns_result_subscription=True,
        trigger_batch_or_sync=AsyncMock(
            return_value=TargetServerTriggerOutcome(
                triggered=False, reason_code=reason_code, skip_reason="not supported is misleading wording"
            )
        ),
    )
    trigger.trigger_job = trigger.trigger_batch_or_sync
    args: tuple = (MagicMock(), trigger, {})
    if consumer != "_get_job":
        args += (ResultClassification.BATCH_RESULT,)
    with pytest.raises(WorkflowEvidenceUnavailable) as error:
        await getattr(spec, consumer)(*args)
    assert error.value.ijt_properties["ijt_reason_code"] == (reason_code or "result_workflow_unavailable")
    assert error.value.ijt_properties["ijt_outcome"] == "blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["_get_combined", "_get_partial", "_get_job"])
async def test_consolidated_consumers_preserve_plain_external_trigger_skip(consumer):
    from specification_tests import test_consolidated_results as spec

    trigger = ExternalResultTrigger()
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    args: tuple = (MagicMock(), trigger, {})
    if consumer != "_get_job":
        args += (ResultClassification.BATCH_RESULT,)
    with patch.object(spec, "ResultCollector", return_value=collector):
        assert await getattr(spec, consumer)(*args) is None
    collector.collect_progression.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("intervention_type", [None, 0, -1, "invalid"])
async def test_delivered_invalid_intervention_type_fails_instead_of_skipping(intervention_type):
    from specification_tests import test_consolidated_results as spec

    result = SimpleNamespace(ResultMetaData=SimpleNamespace(InterventionType=intervention_type))
    with (
        patch.object(spec, "_get_combined", new=AsyncMock(return_value=result)),
        pytest.raises((AssertionError, pytest.fail.Exception)),
    ):
        await spec.test_intervention_result_meta_data_has_non_zero_intervention_type(None, None, {})


@pytest.mark.asyncio
async def test_delivered_intervention_requires_metadata_and_correct_classification():
    from specification_tests import test_consolidated_results as spec

    with patch.object(spec, "_get_combined", new=AsyncMock(return_value=SimpleNamespace())):
        with pytest.raises(AssertionError, match="ResultMetaData"):
            await spec.test_intervention_result_meta_data_has_non_zero_intervention_type(None, None, {})
        with pytest.raises(AssertionError, match="classification"):
            await spec.test_intervention_result_has_intervention_classification(None, None, {})


def test_observed_envelopes_keep_rejected_identity_references_and_duplicates(tmp_path, monkeypatch):
    import json

    from helpers.result_collector import ResultCollector

    trigger, _ = _automatic_counter()
    path = tmp_path / "workflow-actions.jsonl"
    monkeypatch.setenv("IJT_WORKFLOW_ACTIONS_FILE", str(path))
    result = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            ResultId="foreign",
            Classification=ResultClassification.JOB_RESULT,
            IsPartial=False,
            ResultState=1,
            AssociatedEntities=[SimpleNamespace(EntityId="another-tool", EntityOriginId="", EntityType=1)],
        ),
        References=[SimpleNamespace(ResultId="child", ReferenceType=1)],
    )
    collector = ResultCollector(
        MagicMock(),
        {},
        result_observer=lambda value, duplicate: trigger._observe_result("tool", "new-job", "", value, duplicate),
    )
    event = SimpleNamespace(EventId=b"event", Result=result)
    collector._record_event(event)
    collector._record_event(event)
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(records) == 2
    assert records[0]["rejection_reason"] == "tool_identity_mismatch"
    assert records[0]["references"][0]["ResultId"] == "child"
    assert records[1]["duplicate"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence", ["complete", "call_only", "wrong_counter", "wrong_process", "wrong_type", "overflow"]
)
async def test_simulator_counter_route_requires_actual_increment_evidence(evidence):
    from asyncua import ua

    from specification_tests import test_joining_process as spec

    process_id = "batch" if evidence != "wrong_process" else "unrelated"
    entities = [SimpleNamespace(EntityId="tool"), SimpleNamespace(EntityId=process_id)]
    intervention = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            ResultId="intervention",
            Classification=ResultClassification.INTERVENTION_RESULT,
            IsPartial=False,
            ResultState=1,
            AssociatedEntities=entities,
            InterventionType=3 if evidence == "wrong_type" else 2,
        )
    )
    parent = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            Classification=ResultClassification.BATCH_RESULT,
            AssociatedEntities=entities,
            ResultCounters=[SimpleNamespace(CounterType=3, CounterValue=8 if evidence == "wrong_counter" else 4)],
        ),
        References=[SimpleNamespace(ResultId="intervention")],
    )
    capture = ResultEventCapture(
        all_results=() if evidence == "call_only" else (intervention, parent),
        queue_overflow_count=int(evidence == "overflow"),
    )
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_evidence = AsyncMock(return_value=capture)
    with (
        patch.object(spec, "_get_jpm", new=AsyncMock(return_value=MagicMock())),
        patch.object(spec, "_read_required_tool_product_instance_uri", new=AsyncMock(return_value="tool")),
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch(
            "helpers.method_caller.find_and_call_method",
            new=AsyncMock(return_value=MethodCallResult(success=True, output=[0, "OK"])),
        ) as method,
    ):
        args = (
            MagicMock(),
            MagicMock(),
            {spec.NS_IJT_BASE: 7},
            ua.Variant(SimpleNamespace(JoiningProcessId="batch"), ua.VariantType.ExtensionObject),
            5.0,
        )
        if evidence == "complete":
            await spec._verify_simulator_increment_effect(
                *args, result_trigger=SimulatorResultTrigger(MagicMock(), MagicMock(), 7)
            )
        else:
            with pytest.raises(AssertionError, match="call acceptance alone"):
                await spec._verify_simulator_increment_effect(
                    *args, result_trigger=SimulatorResultTrigger(MagicMock(), MagicMock(), 7)
                )
    assert method.call_args.args[1] == BN.INCREMENT_JOINING_PROCESS_COUNTER
    method.assert_awaited_once()


def _automatic_counter(process_id="new-job"):
    profile = build_execution_profile(
        {
            "schema_version": 1,
            "target": {"endpoint": "opc.tcp://offline-counter:4840"},
            "workflow_execution": {
                "approved_workflows": ["counter_intervention"],
                "allow_discovered_processes": True,
                "evidence_reuse": {"enabled": True},
            },
            "cu_execution": {
                "state_changing_methods": {
                    "allowed_methods": ["SelectJoiningProcess", "IncrementJoiningProcessCounter"]
                },
                "counter_effects": [
                    {
                        "method": "IncrementJoiningProcessCounter",
                        "process_policy": "discover_unique",
                        "process_classification": "job",
                    }
                ],
            },
        }
    )
    process = SimpleNamespace(
        JoiningProcessId=process_id,
        JoiningProcessOriginId="origin",
        JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.JOB),
        AssociatedEntities=[],
    )
    trigger = StartSelectedJoiningResultTrigger(
        MagicMock(), MagicMock(), 2, profile, ns_ijt=2, subscription_client=MagicMock()
    )
    trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
    trigger._resolve_tool_piu = AsyncMock(return_value="tool")
    trigger._get_joining_process_list = AsyncMock(return_value=[process])
    trigger._select_joining_process = AsyncMock(return_value=True)
    trigger._make_process_identification = MagicMock(
        return_value=SimpleNamespace(JoiningProcessId=process_id, JoiningProcessOriginId="", SelectionName="")
    )
    return trigger, process


def _intervention_collector(process_id, piu="urn:tool:1", origin=""):
    result = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            ResultId="observed-intervention",
            Classification=6,
            IsPartial=False,
            ResultState=1,
            AssociatedEntities=[
                SimpleNamespace(EntityId=piu, EntityOriginId=""),
                SimpleNamespace(EntityId=process_id, EntityOriginId=origin),
            ],
        )
    )
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_evidence = AsyncMock(return_value=ResultEventCapture(all_results=(result,)))
    return collector


def test_physical_workflow_guard_blocks_changed_manifest(monkeypatch, tmp_path):
    from dataclasses import replace

    from helpers.sut_manifest import manifest_file_sha256

    path = tmp_path / "reviewed.yaml"
    path.write_bytes(b"reviewed")
    trigger, _ = _automatic_counter()
    trigger._profile = replace(trigger._profile, source_path=str(path))
    monkeypatch.setenv("OPCUA_TARGET_MANIFEST_SHA256", manifest_file_sha256(path))
    path.write_bytes(b"changed")
    outcome = trigger._physical_selection_blocker("job")
    assert outcome.execution_outcome == "blocked"
    assert outcome.reason_code == "manifest_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", ["missing", "ambiguous", "wrong_class"])
async def test_dynamic_counter_never_guesses_targets(catalog):
    trigger, process = _automatic_counter()
    if catalog == "wrong_class":
        process.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM
    trigger._get_joining_process_list.return_value = (
        [] if catalog == "missing" else [process, process] if catalog == "ambiguous" else [process]
    )
    with patch("helpers.method_caller.find_and_call_method", new_callable=AsyncMock) as method:
        outcome = await trigger.trigger_counter_effect()
    assert not outcome.triggered and not outcome.mutation_attempted
    method.assert_not_awaited()
    trigger._select_joining_process.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_select", [False, True])
async def test_dynamic_counter_aborts_when_catalog_changes(after_select):
    trigger, process = _automatic_counter()
    trigger._get_joining_process_list.side_effect = [[process], [process], []] if after_select else [[process], []]
    with patch("helpers.method_caller.find_and_call_method", new_callable=AsyncMock) as method:
        outcome = await trigger.trigger_counter_effect()
    assert outcome.reason_code == "target_changed"
    assert not outcome.mutation_attempted
    assert trigger._select_joining_process.await_count == int(after_select)
    method.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("unrelated", [False, True])
async def test_dynamic_counter_uses_current_id_and_never_repeats_uncertain_mutation(unrelated):
    from helpers.result_collector import ResultCollector

    trigger, process = _automatic_counter()
    intervention = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            Classification=ResultClassification.INTERVENTION_RESULT,
            ResultId="intervention",
            IsPartial=False,
            ResultState=1,
            AssociatedEntities=[
                SimpleNamespace(EntityId="tool"),
                SimpleNamespace(EntityId="other" if unrelated else "new-job"),
            ],
        )
    )
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_evidence = AsyncMock(return_value=ResultEventCapture(all_results=(intervention,)))
    with (
        patch(
            "helpers.result_collector.ResultCollector",
            return_value=collector,
            has_owned_ancestry=ResultCollector.has_owned_ancestry,
        ),
        patch(
            "helpers.method_caller.find_and_call_method", new=AsyncMock(return_value=MethodCallResult(success=True))
        ) as method,
    ):
        outcome = await trigger.trigger_counter_effect()
        if not unrelated:
            same_trigger = await trigger.trigger_counter_effect()
            reader, _ = _automatic_counter()
            reader._subscription_client = None
            no_new_subscription = await reader.trigger_counter_effect()
            assert same_trigger.triggered and same_trigger.evidence_reused
            assert no_new_subscription.triggered and no_new_subscription.evidence_reused
            trigger._resolve_tool_piu.return_value = "another-tool"
            retargeted = await trigger.trigger_counter_effect()
            assert retargeted.reason_code == "mutation_retry_prohibited"
            reader._resolve_tool_piu.return_value = "another-tool"
            unbound_reader = await reader.trigger_counter_effect()
            assert not unbound_reader.triggered and unbound_reader.reason_code == "mutation_retry_prohibited"
        next_trigger, _ = _automatic_counter()
        repeated = await next_trigger.trigger_counter_effect()
    assert outcome.triggered is (not unrelated)
    assert outcome.mutation_attempted
    assert repeated.triggered is (not unrelated)
    assert repeated.evidence_reused is (not unrelated)
    method.assert_awaited_once()
    assert method.call_args.args[4].Value.JoiningProcessId == "new-job"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "service_status", ["BadInvalidArgument", "BadUserAccessDenied", "BadMethodInvalid", "BadTypeMismatch", "BadTimeout"]
)
async def test_counter_service_rejection_is_distinct_from_unknown_mutation(service_status):
    from asyncua import ua

    trigger, _ = _automatic_counter()
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    with (
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch(
            "helpers.method_caller.find_and_call_method",
            new=AsyncMock(
                return_value=MethodCallResult(
                    success=False,
                    status_code=getattr(ua.StatusCodes, service_status),
                    error=RuntimeError(service_status),
                )
            ),
        ) as method,
    ):
        outcome = await trigger.trigger_counter_effect()
        repeated = await trigger.trigger_counter_effect()
    assert outcome.execution_outcome == ("inconclusive" if service_status == "BadTimeout" else "failed")
    assert repeated.reason_code == outcome.reason_code
    assert repeated.execution_outcome == outcome.execution_outcome
    assert outcome.skip_reason in repeated.skip_reason
    method.assert_awaited_once()


@pytest.mark.asyncio
async def test_discovery_never_overrides_exact_workflow_restriction():
    trigger, _ = _automatic_counter()
    object.__setattr__(trigger._profile.selection.joining_process, "policy", "exact_match")
    object.__setattr__(trigger._profile.selection.joining_process, "joining_process_id", "old-job")
    outcome = await trigger.trigger_counter_effect()
    assert not outcome.triggered
    trigger._select_joining_process.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_attempts_include_failures_and_stop_at_total_budget():
    trigger, _ = _automatic_counter()
    object.__setattr__(trigger._profile.workflow_execution, "max_total_start_invocations", 2)
    with patch(
        "helpers.method_caller.find_and_call_method",
        new=AsyncMock(return_value=MethodCallResult(success=False, error="unavailable")),
    ) as method:
        for _ in range(4):
            assert not await trigger._start_selected_joining(MagicMock(), "tool", False)
    assert method.await_count == 2


@pytest.mark.asyncio
async def test_unapproved_automatic_scope_contacts_no_controller():
    trigger, _ = _automatic_counter()
    object.__setattr__(trigger._profile.workflow_execution, "allow_discovered_processes", False)
    outcome = await trigger._run_workflow(1, "job")
    assert outcome.reason_code == "candidate_scope_not_approved"
    trigger._get_joining_process_management.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["_run_abort_workflow", "_run_reset_workflow", "trigger_select_process_event", "_trigger_intervention"]
)
@pytest.mark.parametrize("parallel", [False, True])
async def test_all_physical_selection_paths_enforce_scope_and_serial_execution(path, parallel, monkeypatch):
    trigger, _ = _automatic_counter()
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods,
        "allowed_methods",
        [
            "SelectJoiningProcess",
            "StartSelectedJoining",
            "AbortJoiningProcess",
            "ResetJoiningProcess",
            "IncrementJoiningProcessCounter",
        ],
    )
    object.__setattr__(trigger._profile.cu_execution, "counter_effects", [])
    object.__setattr__(trigger._profile.workflow_execution, "allow_discovered_processes", False)
    if parallel:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    outcome = await getattr(trigger, path)()
    assert outcome.reason_code == ("parallel_physical_workflow" if parallel else "candidate_scope_not_approved")
    trigger._get_joining_process_management.assert_not_awaited()
    trigger._select_joining_process.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status, outcome_kind", [(0x80010000, "inconclusive"), (0x40000000, "inconclusive")])
async def test_counter_method_rejection_and_uncertainty_are_distinguished(status, outcome_kind):
    from asyncua import ua

    trigger, _ = _automatic_counter()
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    with (
        patch("helpers.result_collector.ResultCollector", return_value=collector),
        patch(
            "helpers.method_caller.find_and_call_method",
            new=AsyncMock(return_value=MethodCallResult(success=True, output=[ua.StatusCode(status), "rejected"])),
        ),
    ):
        outcome = await trigger.trigger_counter_effect()
    assert not outcome.triggered
    assert outcome.execution_outcome == outcome_kind
    assert outcome.reason_code == ("method_rejected" if outcome_kind == "failed" else "mutation_outcome_unknown")


@pytest.mark.asyncio
async def test_counter_identity_accepts_standard_identification_alias():
    trigger, process = _automatic_counter()
    process.JoiningProcessIdentification = process.JoiningProcessId
    del process.JoiningProcessId
    assert await trigger._counter_target_current(
        MagicMock(), "tool", process, trigger._process_list_fingerprint([process])
    )


@pytest.mark.asyncio
async def test_unique_counter_identity_does_not_depend_on_catalog_order():
    trigger, job = _automatic_counter()
    program = SimpleNamespace(
        JoiningProcessId="program",
        JoiningProcessOriginId="",
        JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.PROGRAM),
    )
    original = trigger._process_list_fingerprint([job, program])
    trigger._get_joining_process_list.return_value = [program, job]
    assert original == trigger._process_list_fingerprint([program, job])
    assert await trigger._counter_target_current(MagicMock(), "tool", job, original)


@pytest.mark.asyncio
@pytest.mark.parametrize("after_select", [False, True])
async def test_normal_candidate_stops_on_changed_catalog_without_starting(after_select):
    trigger, job = _automatic_counter()
    fingerprint = trigger._process_list_fingerprint([job])
    trigger._get_joining_process_list.side_effect = [[job], []] if after_select else [[]]
    trigger._start_selected_joining = AsyncMock()
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    with patch("helpers.result_collector.ResultCollector", return_value=collector):
        outcome = await trigger._run_candidate_workflow(
            MagicMock(),
            "tool",
            job,
            operation_count=1,
            classification="job",
            catalog_fingerprint=fingerprint,
        )
    assert not outcome.triggered and outcome.reason_code == "target_changed"
    assert trigger._select_joining_process.await_count == int(after_select)
    trigger._start_selected_joining.assert_not_awaited()


@pytest.mark.asyncio
async def test_counter_cannot_reuse_success_without_binding_evidence(monkeypatch):
    trigger, _ = _automatic_counter()
    key = (trigger._profile.target.endpoint, "tool", trigger._profile.source_path, 0)
    monkeypatch.setattr(
        "helpers.target_server_triggers._COUNTER_ATTEMPTS",
        {
            key: TargetServerTriggerOutcome(triggered=True, joining_process_id="new-job"),
        },
    )
    outcome = await trigger.trigger_counter_effect()
    assert not outcome.triggered and outcome.reason_code == "mutation_retry_prohibited"
    trigger._select_joining_process.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", ["no_discovery_approval", "no_select_approval", "no_subscription"])
async def test_counter_preconditions_prevent_any_controller_call(denial):
    trigger, _ = _automatic_counter()
    if denial == "no_discovery_approval":
        object.__setattr__(trigger._profile.workflow_execution, "allow_discovered_processes", False)
    elif denial == "no_select_approval":
        object.__setattr__(
            trigger._profile.cu_execution.state_changing_methods, "allowed_methods", ["IncrementJoiningProcessCounter"]
        )
    else:
        trigger._subscription_client = None
    outcome = await trigger.trigger_counter_effect()
    assert not outcome.triggered and not outcome.mutation_attempted
    trigger._get_joining_process_management.assert_not_awaited()


def test_physical_action_journal_is_persisted_before_action_and_errors_are_explicit(tmp_path, monkeypatch):
    trigger, _ = _automatic_counter()
    journal = tmp_path / "actions.jsonl"
    monkeypatch.setenv("IJT_WORKFLOW_ACTIONS_FILE", str(journal))
    trigger._record_workflow_action("counter_attempt", "tool", "current-job", method="IncrementJoiningProcessCounter")
    import json

    record = json.loads(journal.read_text(encoding="utf-8"))
    assert record["joining_process_id"] == "current-job"
    assert record["action"] == "counter_attempt"
    monkeypatch.setenv("IJT_WORKFLOW_ACTIONS_FILE", str(tmp_path / "missing" / "actions.jsonl"))
    with pytest.raises(FileNotFoundError):
        trigger._record_workflow_action("counter_attempt", "tool", "current-job")


@pytest.mark.parametrize("outcome", ["blocked", "inconclusive", "failed"])
def test_combined_result_failure_keeps_reason_instead_of_not_supported(outcome):
    from helpers.cu_coverage_report import WorkflowEvidenceUnavailable
    from specification_tests.test_consolidated_results import _require_triggered

    result = TargetServerTriggerOutcome(
        triggered=False,
        skip_reason="Counter action could not be completed.",
        execution_outcome=outcome,
        reason_code="mutation_retry_prohibited",
        mutation_attempted=outcome != "blocked",
    )
    with pytest.raises(pytest.fail.Exception if outcome == "failed" else WorkflowEvidenceUnavailable) as error:
        _require_triggered(result)
    if outcome != "failed":
        assert isinstance(error.value, WorkflowEvidenceUnavailable)
        assert error.value.ijt_properties["ijt_reason_code"] == "mutation_retry_prohibited"


@pytest.mark.parametrize("selector", [{"joining_process_id": ""}, {"invalid": "current-job"}])
def test_exact_selector_never_falls_back_for_missing_or_invalid_fields(selector):
    from helpers.process_selectors import matching_processes

    assert matching_processes([{"id": "current-job"}], selector, next(iter(selector))) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_node", "no_process", "changed", "repeat", "no_exact", "unapproved"])
async def test_legacy_intervention_is_exact_bound_approved_and_never_retried(case):
    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.cu_execution, "counter_effects", [])
    object.__setattr__(trigger._profile.selection.joining_process, "policy", "exact_match")
    object.__setattr__(trigger._profile.selection.joining_process, "joining_process_id", "new-job")
    if case == "no_node":
        trigger._get_joining_process_management.return_value = None
    elif case == "no_process":
        trigger._get_joining_process_list.return_value = []
    elif case == "changed":
        trigger._get_joining_process_list.side_effect = [[process], []]
    elif case == "no_exact":
        object.__setattr__(trigger._profile.selection.joining_process, "policy", "first_compatible")
    elif case == "unapproved":
        object.__setattr__(trigger._profile.workflow_execution, "approved_workflows", [])
    intervention = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            ResultId="intervention",
            Classification=6,
            ResultState=1,
            IsPartial=False,
            AssociatedEntities=[
                SimpleNamespace(EntityId="tool", EntityOriginId=""),
                SimpleNamespace(EntityId="new-job", EntityOriginId=""),
            ],
        )
    )
    collector = MagicMock()
    collector.__aenter__ = AsyncMock(return_value=collector)
    collector.__aexit__ = AsyncMock(return_value=None)
    collector.collect_evidence = AsyncMock(return_value=ResultEventCapture(all_results=(intervention,)))
    with (
        patch(
            "helpers.method_caller.find_and_call_method", new=AsyncMock(return_value=MethodCallResult(success=True))
        ) as method,
        patch("helpers.result_collector.ResultCollector", return_value=collector),
    ):
        outcome = await trigger._trigger_intervention()
        if case == "repeat":
            assert outcome.triggered
            assert outcome.result_progression.final_result is intervention
            outcome = await trigger._trigger_intervention()
            method.assert_awaited_once()
            assert outcome.reason_code == "mutation_retry_prohibited"
        else:
            method.assert_not_awaited()
    assert not outcome.triggered


@pytest.mark.asyncio
async def test_candidate_with_operations_but_no_required_proof_never_retargets():
    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.selection.joining_process, "policy", "all_compatible")
    other = SimpleNamespace(
        JoiningProcessId="other-job",
        JoiningProcessOriginId="other",
        JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.JOB),
    )
    trigger._get_joining_process_list.return_value = [process, other]
    trigger._run_candidate_workflow = AsyncMock(
        return_value=TargetServerTriggerOutcome(
            triggered=False,
            starts_issued=1,
            results_confirmed=1,
            skip_reason="Single operation confirmed but required Job completion was not proved.",
        )
    )
    assert not (await trigger._run_workflow(1, "job")).triggered
    trigger._run_candidate_workflow.assert_awaited_once()


def test_unknown_result_classification_has_no_automatic_candidates():
    trigger, process = _automatic_counter()
    assert trigger._choose_joining_processes([process], "undefined_classification") == []


@pytest.mark.asyncio
async def test_all_compatible_cannot_pass_with_unattempted_candidates_after_start_budget():
    trigger, process = _automatic_counter()
    object.__setattr__(trigger._profile.selection.joining_process, "policy", "all_compatible")
    object.__setattr__(trigger._profile.workflow_execution, "max_total_start_invocations", 1)
    other = SimpleNamespace(
        JoiningProcessId="other-job",
        JoiningProcessOriginId="other",
        JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.JOB),
    )
    trigger._get_joining_process_list.return_value = [process, other]

    async def candidate(*args, **kwargs):
        assert await trigger._start_selected_joining(MagicMock(), "tool", False)
        return TargetServerTriggerOutcome(
            triggered=True, joining_process_id="new-job", starts_issued=1, results_confirmed=1
        )

    trigger._run_candidate_workflow = AsyncMock(side_effect=candidate)
    with patch(
        "helpers.method_caller.find_and_call_method", new=AsyncMock(return_value=MethodCallResult(success=True))
    ) as method:
        outcome = await trigger._run_workflow(1, "job")
    assert not outcome.triggered
    assert outcome.reason_code == "start_budget_exhausted"
    assert outcome.proven_process_ids == ("new-job",)
    method.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidate_limit,total_start_limit,expected_starts,expected_complete",
    [(3, 6, 6, True), (3, 3, 3, False), (1, 6, 2, True)],
)
async def test_multi_candidate_deadline_preserves_approved_scope_and_start_caps(
    monkeypatch, candidate_limit, total_start_limit, expected_starts, expected_complete
):
    trigger, _ = _automatic_counter()
    workflow = trigger._profile.workflow_execution
    object.__setattr__(
        workflow, "approved_workflows", (*workflow.approved_workflows, "remote_start_multi_operation_job")
    )
    object.__setattr__(trigger._profile.selection.joining_process, "policy", "all_compatible")
    object.__setattr__(workflow, "max_candidates", candidate_limit)
    object.__setattr__(workflow, "max_start_invocations", 2)
    object.__setattr__(workflow, "max_total_start_invocations", total_start_limit)
    object.__setattr__(workflow, "consecutive_start_delay_seconds", 0)
    object.__setattr__(workflow.expected_results, "timeout_seconds", 3)
    object.__setattr__(trigger._profile.cu_execution, "default_timeout_seconds", 1)
    object.__setattr__(
        trigger._profile.cu_execution.state_changing_methods,
        "allowed_methods",
        (*trigger._profile.cu_execution.state_changing_methods.allowed_methods, "StartSelectedJoining"),
    )
    processes = [
        SimpleNamespace(
            JoiningProcessId=f"job-{index}",
            JoiningProcessOriginId="",
            JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.JOB),
            AssociatedEntities=[],
        )
        for index in range(3)
    ]
    trigger._get_joining_process_list.return_value = processes
    elapsed = 0
    deadline = 0

    async def virtual_wait_for(awaitable, timeout):
        nonlocal deadline
        deadline = timeout
        outcome = await awaitable
        if elapsed > deadline:
            raise TimeoutError
        return outcome

    async def candidate(jpm, piu, process, **kwargs):
        nonlocal elapsed
        elapsed += 3  # Discovery, selection and context-check calls.
        required_starts = trigger._process_start_limit(process)
        starts = min(required_starts, total_start_limit - trigger._start_attempts)
        for _ in range(starts):
            assert await trigger._start_selected_joining(jpm, piu, False)
            # Advance simulated method/result waits without wall-clock sleeps.
            elapsed += 4
            if elapsed > deadline:
                raise TimeoutError
        elapsed += 3  # Final result observation.
        return TargetServerTriggerOutcome(
            triggered=starts == required_starts,
            joining_process_id=process.JoiningProcessId,
            operation_count=starts,
            starts_issued=starts,
            results_confirmed=starts,
        )

    trigger._run_candidate_workflow = AsyncMock(side_effect=candidate)
    monkeypatch.setattr("helpers.target_server_triggers.asyncio.wait_for", virtual_wait_for)
    with patch(
        "helpers.method_caller.find_and_call_method", new=AsyncMock(return_value=MethodCallResult(success=True))
    ) as method:
        outcome = await trigger._trigger_operations(2, classification="job")

    assert outcome.triggered is expected_complete
    assert outcome.reason_code != "workflow_deadline_exhausted"
    assert outcome.starts_issued == expected_starts
    assert trigger._start_attempts == expected_starts
    assert method.await_count == expected_starts
    assert len(outcome.candidate_process_ids) <= candidate_limit
    assert trigger._workflow_deadline is None


@pytest.mark.asyncio
async def test_physical_counter_refuses_parallel_pytest_workers(monkeypatch):
    trigger, _ = _automatic_counter()
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    outcome = await trigger.trigger_counter_effect()
    assert outcome.reason_code == "parallel_physical_workflow"
    trigger._get_joining_process_management.assert_not_awaited()


class TestTargetServerTriggerOutcome:
    def test_is_subclass_of_trigger_outcome(self):
        o = TargetServerTriggerOutcome(triggered=True)
        assert isinstance(o, TriggerOutcome)

    def test_target_server_fields_default(self):
        o = TargetServerTriggerOutcome(triggered=False, skip_reason="x")
        assert o.trigger_mode == ""
        assert o.product_instance_uri == ""
        assert o.joining_process_id == ""
        assert o.operation_count == 0
        assert o.starts_issued == 0
        assert o.results_confirmed == 0
        assert o.pre_trigger_baseline == {}
        assert o.candidate_process_ids == ()
        assert o.proven_process_ids == ()
        assert o.rejected_process_ids == ()

    def test_starts_and_confirmations_are_reported_separately(self):
        """Started-but-unconfirmed evidence must be distinguishable."""
        o = TargetServerTriggerOutcome(
            triggered=False,
            operation_count=2,
            starts_issued=2,
            results_confirmed=1,
        )
        assert o.starts_issued == 2
        assert o.results_confirmed == 1
        assert o.operation_count == o.starts_issued


@pytest.mark.asyncio
async def test_target_combined_result_uses_only_trigger_owned_subscription():
    from specification_tests.test_consolidated_results import _get_combined

    final_result = MagicMock()
    progression = ResultProgression(
        classification=ResultClassification.BATCH_RESULT,
        final_result=final_result,
        all_results=(final_result,),
    )
    trigger = MagicMock()
    trigger.owns_result_subscription = True
    trigger.get_reusable_progression = AsyncMock(return_value=None)
    trigger.trigger_batch_or_sync = AsyncMock(
        return_value=TargetServerTriggerOutcome(
            triggered=True,
            result_progression=progression,
        )
    )
    trigger.remember_result_progression = MagicMock(return_value=True)

    with patch("specification_tests.test_consolidated_results.ResultCollector") as collector_type:
        result = await _get_combined(
            MagicMock(),
            trigger,
            {},
            ResultClassification.BATCH_RESULT,
        )

    assert result is final_result
    collector_type.assert_not_called()
    trigger.trigger_batch_or_sync.assert_awaited_once()


class TestRunScopedEvidenceStore:
    @pytest.mark.asyncio
    async def test_owned_single_is_remembered_for_content_but_not_for_fresh_or_unfinished_work(self):
        from helpers.result_collector import collect_single_evidence
        from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE

        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"evidence_reuse": {"enabled": True}, "max_start_invocations": 6},
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(), MagicMock(), 2, profile, subscription_client=MagicMock()
        )
        process = SimpleNamespace(
            JoiningProcessId="program",
            JoiningProcessOriginId="origin",
            JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.PROGRAM),
        )
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="tool")
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        single = SimpleNamespace(
            ResultMetaData=SimpleNamespace(Classification=1, IsPartial=False, ResultState=1, ResultId="single")
        )
        progression = ResultProgression(classification=1, final_result=single, all_results=(single,))

        async def acquire(*args, **kwargs):
            trigger._pending_evidence_key = trigger._workflow_evidence_key(
                piu="tool",
                process_id="program",
                process_origin_id="origin",
                processes=[process],
                classification=1,
                selection_policy="first_compatible",
                operation_count=1,
                require_partials=False,
            )
            return TargetServerTriggerOutcome(triggered=True, result_progression=progression)

        trigger.trigger_single = AsyncMock(side_effect=acquire)
        assert await collect_single_evidence(None, trigger, {}, 0) is single
        assert await collect_single_evidence(None, trigger, {}, 0) is single
        trigger.trigger_single.assert_awaited_once()
        assert await collect_single_evidence(None, trigger, {}, 0, fresh=True) is single
        assert trigger.trigger_single.await_count == 2
        _RUN_SCOPED_EVIDENCE.mark_unfinished(
            profile.target.endpoint,
            "tool",
            TargetServerTriggerOutcome(triggered=False, skip_reason="Previous operation is unresolved"),
        )
        assert await trigger.get_reusable_progression(ResultClassification.SINGLE_RESULT) is None

    def test_accepts_only_complete_lossless_progression(self):
        store = RunScopedEvidenceStore()
        key = ("evidence-key",)
        complete = SimpleNamespace(is_complete=True, queue_overflow_count=0)
        incomplete = SimpleNamespace(is_complete=False, queue_overflow_count=0)
        overflowed = SimpleNamespace(is_complete=True, queue_overflow_count=1)

        assert store.put(key, incomplete) is False
        assert store.put(key, overflowed) is False
        assert store.put(key, complete) is True
        assert store.get(key) is complete
        store.clear()
        assert store.get(key) is None

    @pytest.mark.asyncio
    async def test_trigger_reuses_only_matching_fresh_process_fingerprint(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://evidence-test:4840"},
                "workflow_execution": {"evidence_reuse": {"enabled": True}},
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        process = MagicMock(JoiningProcessId="Batch-1", JoiningProcessOriginId="Origin-1")
        process.JoiningProcessMetaData.Classification = JoiningProcessClassification.BATCH
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        trigger._observed_server_epoch = await trigger._read_observed_server_epoch() or ()
        trigger._pending_evidence_key = trigger._workflow_evidence_key(
            piu="Tool-1",
            process_id="Batch-1",
            process_origin_id="Origin-1",
            processes=[process],
            classification=ResultClassification.BATCH_RESULT,
            selection_policy="first_compatible",
            operation_count=3,
            require_partials=False,
        )
        progression = SimpleNamespace(
            classification=ResultClassification.BATCH_RESULT,
            is_complete=True,
            queue_overflow_count=0,
        )

        assert trigger.remember_result_progression(progression) is True
        assert await trigger.get_reusable_progression(ResultClassification.BATCH_RESULT, 3) is progression
        assert await trigger.get_reusable_progression(ResultClassification.BATCH_RESULT, 2) is None
        assert (
            await trigger.get_reusable_progression(
                ResultClassification.BATCH_RESULT,
                3,
                require_partials=True,
            )
            is None
        )

        reconnected = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        reconnected._get_joining_process_management = AsyncMock(return_value=MagicMock())
        reconnected._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        reconnected._get_joining_process_list = AsyncMock(return_value=[process])
        assert await reconnected.get_reusable_progression(ResultClassification.BATCH_RESULT, 3) is None

        changed = MagicMock(JoiningProcessId="Batch-1", JoiningProcessOriginId="Origin-2")
        changed.JoiningProcessMetaData.Classification = JoiningProcessClassification.BATCH
        trigger._get_joining_process_list.return_value = [changed]
        assert await trigger.get_reusable_progression(ResultClassification.BATCH_RESULT, 3) is None

    @pytest.mark.asyncio
    async def test_observed_restart_or_missing_incarnation_prevents_evidence_reuse(self):
        trigger, process = _automatic_counter()
        trigger._observed_server_epoch = ("server", "earlier-start")
        key = trigger._workflow_evidence_key(
            piu="tool",
            process_id=process.JoiningProcessId,
            process_origin_id="origin",
            processes=[process],
            classification=ResultClassification.JOB_RESULT,
            selection_policy="first_compatible",
            operation_count=6,
            require_partials=False,
        )
        import helpers.target_server_triggers as module

        module._RUN_SCOPED_EVIDENCE.put(
            key, ResultProgression(classification=4, final_result=SimpleNamespace(), all_results=())
        )
        trigger._read_observed_server_epoch = AsyncMock(return_value=("server", "later-start"))
        assert await trigger.get_reusable_progression(ResultClassification.JOB_RESULT) is None
        trigger._read_observed_server_epoch.return_value = None
        assert await trigger.get_reusable_progression(ResultClassification.JOB_RESULT) is None

    @pytest.mark.asyncio
    async def test_reuse_short_circuits_when_disabled_or_management_is_missing(self):
        disabled = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            build_execution_profile({"schema_version": 1}),
        )
        assert await disabled.get_reusable_progression(ResultClassification.BATCH_RESULT) is None
        assert disabled.remember_result_progression(SimpleNamespace(classification=3)) is False

        enabled_profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"evidence_reuse": {"enabled": True}},
            }
        )
        enabled = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, enabled_profile)
        enabled._get_joining_process_management = AsyncMock(return_value=None)
        assert await enabled.get_reusable_progression(ResultClassification.BATCH_RESULT) is None


class TestPhysicalWorkflowSafety:
    @staticmethod
    def _identifier_profile():
        return build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SendIdentifiers", "SendTextIdentifiers", "ResetIdentifiers"],
                    },
                    "identifier_workflows": {"enabled": True},
                },
                "workflow_execution": {
                    "approved_workflows": [
                        "structured_identifier_round_trip",
                        "text_identifier_round_trip",
                    ]
                },
            }
        )

    @pytest.mark.asyncio
    async def test_identifier_failure_still_runs_selective_cleanup(self):
        profile = self._identifier_profile()
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile, ns_ijt=2)
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        calls = [
            MethodCallResult(success=True),
            MethodCallResult(success=True, output=[]),
            MethodCallResult(success=True),
            MethodCallResult(success=True, output=[]),
        ]

        with patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=calls)) as method:
            outcome = await trigger.run_identifier_round_trip(structured=False)

        assert outcome.triggered is False
        assert "did not return" in (outcome.skip_reason or "")
        assert method.await_count == 4
        cleanup_args = method.await_args_list[-2].args
        assert cleanup_args[1] == BN.RESET_IDENTIFIERS
        assert cleanup_args[-2].Value is False
        assert cleanup_args[-1].Value is False

    @pytest.mark.asyncio
    async def test_identifier_cleanup_failure_is_reported(self):
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            self._identifier_profile(),
            ns_ijt=2,
        )
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        calls = [
            MethodCallResult(success=True),
            MethodCallResult(success=True, output=["IJT-TEST-VALUE"]),
            MethodCallResult(success=False, error="reset failed"),
        ]

        with (
            patch("helpers.target_server_triggers.uuid.uuid4", return_value=SimpleNamespace(hex="VALUE")),
            patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=calls)) as method,
        ):
            outcome = await trigger.run_identifier_round_trip(structured=False)

        assert outcome.triggered is False
        assert "Final selective cleanup failed" in (outcome.skip_reason or "")
        assert outcome.reason_code == "identifier_cleanup_unproven"
        assert method.await_count == 3
        assert len([call for call in method.await_args_list if call.args[1] == BN.RESET_IDENTIFIERS]) == 1

    @pytest.mark.asyncio
    async def test_identifier_send_failure_still_attempts_selective_cleanup(self):
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            self._identifier_profile(),
            ns_ijt=2,
        )
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")

        with patch(
            "helpers.method_caller.find_and_call_method",
            new=AsyncMock(
                side_effect=[
                    MethodCallResult(success=False, error="send failed"),
                    MethodCallResult(success=True),
                    MethodCallResult(success=True, output=[]),
                ]
            ),
        ) as method:
            outcome = await trigger.run_identifier_round_trip(structured=False)

        assert outcome.triggered is False
        assert "SendTextIdentifiers failed" in (outcome.skip_reason or "")
        assert method.await_count == 3
        assert method.await_args_list[-2].args[1] == BN.RESET_IDENTIFIERS

    @pytest.mark.asyncio
    async def test_identifier_remaining_after_reset_is_reported(self):
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            self._identifier_profile(),
            ns_ijt=2,
        )
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        calls = [
            MethodCallResult(success=True),
            MethodCallResult(success=True, output=["IJT-TEST-VALUE"]),
            MethodCallResult(success=True),
            MethodCallResult(success=True, output=["IJT-TEST-VALUE"]),
        ]

        with (
            patch("helpers.target_server_triggers.uuid.uuid4", return_value=SimpleNamespace(hex="VALUE")),
            patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=calls)),
        ):
            outcome = await trigger.run_identifier_round_trip(structured=False)

        assert outcome.triggered is False
        assert "cleanup could not be verified" in (outcome.skip_reason or "")
        assert outcome.reason_code == "identifier_cleanup_unproven"
        assert outcome.claim_mismatch is True

    @pytest.mark.asyncio
    async def test_dedicated_reset_all_requires_approval_and_verifies_empty_state(self):
        denied = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            self._identifier_profile(),
            ns_ijt=2,
        )
        assert (await denied.reset_all_identifiers()).triggered is False

        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {"allowed_methods": ["ResetIdentifiers"]},
                    "identifier_workflows": {"allow_reset_all": True},
                },
                "workflow_execution": {"approved_workflows": ["reset_all_identifiers"]},
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile, ns_ijt=2)
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        with patch(
            "helpers.method_caller.find_and_call_method",
            new=AsyncMock(
                side_effect=[
                    MethodCallResult(success=True),
                    MethodCallResult(success=True, output=[]),
                ]
            ),
        ) as method:
            outcome = await trigger.reset_all_identifiers()

        assert outcome.triggered is True
        reset_args = method.await_args_list[0].args
        assert reset_args[1] == BN.RESET_IDENTIFIERS
        assert reset_args[-3].Value == []
        assert reset_args[-2].Value is True
        assert reset_args[-1].Value is False

    @pytest.mark.asyncio
    async def test_structured_identifier_rejects_missing_loaded_type(self):
        from asyncua import ua

        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            self._identifier_profile(),
            ns_ijt=2,
        )
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")

        with patch.object(ua, "EntityDataType", None, create=True):
            outcome = await trigger.run_identifier_round_trip(structured=True)

        assert outcome.triggered is False
        assert "EntityDataType is unavailable" in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_asset_method_set_discovery_handles_missing_and_resolved_nodes(self):
        client = MagicMock()
        client.get_namespace_index = AsyncMock(return_value=3)
        trigger = StartSelectedJoiningResultTrigger(client, MagicMock(), 2, self._identifier_profile(), ns_ijt=2)
        trigger._resolve_ijt_namespace_index = AsyncMock(return_value=2)
        method_set = MagicMock()

        with (
            patch(
                "helpers.node_discovery.find_child_by_browse_name",
                new=AsyncMock(side_effect=[None, MagicMock()]),
            ),
            patch(
                "helpers.node_discovery.find_method_set",
                new=AsyncMock(return_value=method_set),
            ) as find_method_set,
        ):
            assert await trigger._get_asset_method_set() is None
            assert await trigger._get_asset_method_set() is method_set

        client.get_namespace_index.assert_awaited_once()
        find_method_set.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_identifier_workflow_enforces_enablement_authorization_and_context(self):
        disabled = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            build_execution_profile({"schema_version": 1}),
        )
        assert (await disabled.run_identifier_round_trip(structured=False)).triggered is False

        profile = self._identifier_profile()
        unauthorized_profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {"identifier_workflows": {"enabled": True}},
                "workflow_execution": {
                    "approved_workflows": [
                        "structured_identifier_round_trip",
                        "text_identifier_round_trip",
                    ]
                },
            }
        )
        unauthorized = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, unauthorized_profile)
        assert (await unauthorized.run_identifier_round_trip(structured=False)).triggered is False

        missing_context = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        missing_context._get_asset_method_set = AsyncMock(return_value=None)
        missing_context._resolve_tool_piu = AsyncMock(return_value="")
        assert (await missing_context.run_identifier_round_trip(structured=False)).triggered is False

    @pytest.mark.asyncio
    async def test_structured_identifier_round_trip_verifies_and_cleans_owned_value(self):
        from asyncua import ua

        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            self._identifier_profile(),
            ns_ijt=2,
        )
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        captured: dict[str, str] = {}
        active: dict[str, object] = {}

        async def call_method(_parent, method_name, _ns, *args, **_kwargs):
            if method_name == BN.SEND_IDENTIFIERS:
                ent = args[1].Value[0]
                assert len(ent.Name) <= 26, f"Entity.Name {ent.Name!r} exceeds 26-char OPCUA| limit"
                captured["name"] = ent.Name
                captured["value"] = ent.EntityId
                active[ent.Name] = ent
                return MethodCallResult(success=True, output=[0, ua.LocalizedText("Success", "en-US")])
            if method_name == BN.RESET_IDENTIFIERS:
                for n in args[1].Value:
                    if n not in active:
                        return MethodCallResult(
                            success=False,
                            status_code=0x40000000,
                            output=[2, ua.LocalizedText(f"Identifier with name '{n}' not found", "en-US")],
                        )
                    active.pop(n)
                return MethodCallResult(success=True, output=[0, ua.LocalizedText("Success", "en-US")])
            if method_name == BN.GET_IDENTIFIERS:
                requested_names = list(args[1].Value)
                if requested_names:
                    for n in requested_names:
                        if n not in active:
                            return MethodCallResult(
                                success=False,
                                status_code=0x40000000,
                                output=[2, ua.LocalizedText(f"Identifier with name '{n}' not found", "en-US")],
                            )
                    return MethodCallResult(
                        success=True,
                        output=[[active[n] for n in requested_names], 0, ua.LocalizedText("Success", "en-US")],
                    )
                return MethodCallResult(
                    success=True,
                    output=[list(active.values()), 0, ua.LocalizedText("Success", "en-US")],
                )
            return MethodCallResult(success=True)

        with (
            patch.object(ua, "EntityDataType", SimpleNamespace, create=True),
            patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call_method)),
        ):
            outcome = await trigger.run_identifier_round_trip(structured=True)

        assert outcome.triggered is True
        assert len(captured["name"]) <= 26
        assert captured["value"].startswith("IJT-TEST-")
        assert outcome.expected_event_entity_ids == (captured["value"],)

    @pytest.mark.asyncio
    async def test_structured_identifier_domain_rejection_recovers_without_scope_poisoning(self):
        from asyncua import ua

        from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE

        _RUN_SCOPED_EVIDENCE.clear()
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            self._identifier_profile(),
            ns_ijt=2,
        )
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")

        async def call_method(_parent, method_name, _ns, *args, **_kwargs):
            before = _kwargs.get("before_dispatch")
            if callable(before):
                before()
            if method_name == BN.SEND_IDENTIFIERS:
                return MethodCallResult(
                    success=False,
                    status_code=0x40000000,
                    output=[2, ua.LocalizedText("Identifier list is full", "en-US")],
                )
            if method_name == BN.RESET_IDENTIFIERS:
                return MethodCallResult(
                    success=False,
                    status_code=0x40000000,
                    output=[2, ua.LocalizedText("Identifier not found", "en-US")],
                )
            if method_name == BN.GET_IDENTIFIERS:
                return MethodCallResult(
                    success=True,
                    output=[[], 0, ua.LocalizedText("", "en-US")],
                )
            return MethodCallResult(success=True)

        with (
            patch.object(ua, "EntityDataType", SimpleNamespace, create=True),
            patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call_method)),
        ):
            outcome = await trigger.run_identifier_round_trip(structured=True)

        assert outcome.triggered is False
        assert outcome.claim_mismatch is True
        assert "Identifier list is full" in (outcome.skip_reason or "")
        assert outcome.reason_code != "identifier_cleanup_unproven"
        assert trigger._unfinished_process_outcome("Tool-1") is None

    @pytest.mark.asyncio
    async def test_call_authorized_identifier_method_uses_preserving_status_route_and_wraps_uncertain(self):
        from asyncua import ua

        from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE

        _RUN_SCOPED_EVIDENCE.clear()
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            self._identifier_profile(),
            ns_ijt=2,
        )
        fake_method_node = MagicMock()
        fake_method_node.nodeid = ua.NodeId(1001, 2)
        fake_method_node.read_browse_name = AsyncMock(return_value=ua.QualifiedName(BN.RESET_IDENTIFIERS, 2))
        fake_parent = MagicMock()
        fake_parent.nodeid = ua.NodeId(1000, 2)
        fake_parent.session.call = AsyncMock(
            return_value=[
                SimpleNamespace(
                    StatusCode=ua.StatusCode(0x40000000),
                    OutputArguments=[ua.Variant(2), ua.Variant("Identifier not found")],
                    InputArgumentResults=[],
                )
            ]
        )
        trigger._get_asset_method_set = AsyncMock(return_value=fake_parent)
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")

        with patch("helpers.method_caller.find_child_by_browse_name", new=AsyncMock(return_value=fake_method_node)):
            err_outcome, call_result = await trigger.call_authorized_identifier_method(
                BN.RESET_IDENTIFIERS,
                ua.Variant(["IJT_ABS_1234"], ua.VariantType.String, is_array=True),
                ua.Variant(False, ua.VariantType.Boolean),
                ua.Variant(False, ua.VariantType.Boolean),
            )

        assert err_outcome is None
        assert call_result is not None
        assert call_result.success is False
        assert call_result.status_code == 0x40000000
        assert "Uncertain" in str(call_result.error)
        assert trigger._unfinished_process_outcome("Tool-1") is None

    @pytest.mark.asyncio
    async def test_text_identifier_round_trip_resolves_server_assigned_entity_names(self):
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            self._identifier_profile(),
            ns_ijt=2,
        )
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        captured: dict[str, object] = {}
        queries: list[list[str]] = []

        async def call_method(_parent, method_name, _ns, *args, **_kwargs):
            if method_name == BN.SEND_TEXT_IDENTIFIERS:
                captured["sent"] = list(args[1].Value)
                return MethodCallResult(success=True)
            if method_name == BN.GET_IDENTIFIERS:
                queries.append(list(args[1].Value))
                if captured.get("reset_called"):
                    return MethodCallResult(success=True, output=[])
                sent_vals = captured["sent"]
                assert isinstance(sent_vals, list)
                return MethodCallResult(
                    success=True,
                    output=[SimpleNamespace(Name="TextIdentifier_1", EntityId=sent_vals[0], EntityType=0)],
                )
            if method_name == BN.RESET_IDENTIFIERS:
                captured["reset_called"] = True
                captured["reset_names"] = list(args[1].Value)
                captured["reset_all"] = args[2].Value
                return MethodCallResult(success=True)
            return MethodCallResult(success=True)

        with patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call_method)):
            outcome = await trigger.run_identifier_round_trip(structured=False)

        assert outcome.triggered is True
        assert queries == [[], []]
        assert captured["reset_names"] == ["TextIdentifier_1"]
        assert captured["reset_all"] is False

    @pytest.mark.asyncio
    async def test_ensure_clean_identifier_baseline_runs_reset_all_once_per_target(self):
        from asyncua import ua

        from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE

        _RUN_SCOPED_EVIDENCE.clear()
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://controller.example:40451"},
                "cu_execution": {
                    "state_changing_methods": {"allowed_methods": ["ResetIdentifiers"]},
                    "identifier_workflows": {"enabled": True, "allow_reset_all": True},
                },
                "workflow_execution": {"approved_workflows": ["reset_all_identifiers"]},
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile, ns_ijt=2)
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")

        async def call_method(_parent, method_name, _ns, *_args, **kwargs):
            before = kwargs.get("before_dispatch")
            if callable(before):
                before()
            if method_name == BN.RESET_IDENTIFIERS:
                return MethodCallResult(success=True, output=[0, ua.LocalizedText("Success", "en-US")])
            return MethodCallResult(success=True, output=[[], 0, ua.LocalizedText("Success", "en-US")])

        with patch(
            "helpers.method_caller.find_and_call_method",
            new=AsyncMock(side_effect=call_method),
        ) as method:
            first = await trigger.ensure_clean_identifier_baseline()
            second = await trigger.ensure_clean_identifier_baseline()

        assert first is None
        assert second is None
        assert trigger._claim_controlled_scope("Tool-1") is None
        assert method.await_count == 2
        assert method.await_args_list[0].args[1] == BN.RESET_IDENTIFIERS
        assert method.await_args_list[0].args[-2].Value is True

    @pytest.mark.asyncio
    async def test_identifier_result_workflow_supports_multi_entity_cache_and_selective_pre_reset(self):
        from asyncua import ua

        from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE

        _RUN_SCOPED_EVIDENCE.clear()
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://controller.example:40451"},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": [
                            "SendIdentifiers",
                            "SendTextIdentifiers",
                            "ResetIdentifiers",
                        ]
                    },
                    "identifier_workflows": {"enabled": True, "allow_reset_all": True},
                },
                "workflow_execution": {
                    "approved_workflows": [
                        "structured_identifier_round_trip",
                        "text_identifier_round_trip",
                        "reset_all_identifiers",
                    ]
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile, ns_ijt=2)
        trigger._get_asset_method_set = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        active: dict[str, SimpleNamespace] = {}
        fake_result = SimpleNamespace(ResultMetaData=SimpleNamespace(ResultId="RES-ID-1"))

        async def call_method(_parent, method_name, _ns, *args, **_kwargs):
            before = _kwargs.get("before_dispatch")
            if callable(before):
                before()
            if method_name == BN.SEND_IDENTIFIERS:
                for ent in args[1].Value:
                    active[ent.Name] = ent
                return MethodCallResult(success=True, output=[0, ua.LocalizedText("Success", "en-US")])
            if method_name == BN.RESET_IDENTIFIERS:
                if args[2].Value is True:
                    active.clear()
                else:
                    for name in args[1].Value:
                        active.pop(name, None)
                return MethodCallResult(success=True, output=[0, ua.LocalizedText("Success", "en-US")])
            if method_name == BN.GET_IDENTIFIERS:
                return MethodCallResult(
                    success=True,
                    output=[list(active.values()), 0, ua.LocalizedText("Success", "en-US")],
                )
            return MethodCallResult(success=True)

        async def fake_collect(_sub_client, inner_trigger, _ns, _rtype, *, fresh=False):
            assert fresh is True
            assert inner_trigger._claim_controlled_scope("Tool-1") is None
            return fake_result

        with (
            patch.object(ua, "EntityDataType", SimpleNamespace, create=True),
            patch("helpers.method_caller.find_and_call_method", new=AsyncMock(side_effect=call_method)),
            patch("helpers.result_collector.collect_single_evidence", new=AsyncMock(side_effect=fake_collect)) as coll,
        ):
            outcome1, res1 = await trigger.run_identifier_result_workflow(
                MagicMock(),
                {},
                structured=True,
                entities_spec=[
                    ("IJT_TARGET", "VAL-TARGET", 21, True),
                    ("IJT_SENTINEL", "VAL-SENTINEL", 22, True),
                ],
                reset_values_before_result=["VAL-TARGET"],
                cache_key="multi_test",
            )
            outcome2, res2 = await trigger.run_identifier_result_workflow(
                MagicMock(),
                {},
                structured=True,
                entities_spec=[("IJT_TARGET", "VAL-TARGET", 21, True)],
                cache_key="multi_test",
            )

        assert outcome1.triggered is True
        assert res1 is fake_result
        assert outcome2.triggered is True
        assert outcome2.evidence_reused is True
        assert res2 is fake_result
        assert coll.await_count == 1
        assert active == {}
        assert _RUN_SCOPED_EVIDENCE._records == {}

    @pytest.mark.asyncio
    async def test_workflow_event_adapter_maps_only_known_physical_causes(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {
                    "event": {
                        "mode": "workflow_actions",
                        "actions": {
                            "select_process_event": "select_process_event",
                            "asset_enable_state_event": "asset_enable_state_event",
                        },
                    }
                },
            }
        )
        trigger = WorkflowActionEventTrigger(MagicMock(), MagicMock(), 2, profile)
        trigger._driver = MagicMock()
        trigger._driver.trigger_select_process_event = AsyncMock(return_value=TriggerOutcome(triggered=True))
        trigger._driver.trigger_asset_enable_event = AsyncMock(return_value=TriggerOutcome(triggered=True))

        from helpers.namespaces import SimulateEventType

        selected = await trigger.trigger_event(SimulateEventType.PROGRAM_SELECTED)
        disabled = await trigger.trigger_event(SimulateEventType.ASSET_DISABLED)
        unsupported = await trigger.trigger_event(SimulateEventType.TOOL_CONNECTED)

        assert selected.triggered is True
        assert disabled.triggered is True
        trigger._driver.trigger_select_process_event.assert_awaited_once_with()
        trigger._driver.trigger_asset_enable_event.assert_awaited_once_with(False)
        assert unsupported.triggered is False
        assert trigger.is_simulator is False
        assert trigger.active_event_timeout_s == profile.triggers.event.timeout_seconds
        assert trigger.passive_observation_timeout_s == profile.triggers.event.timeout_seconds
        assert (await trigger.trigger_event(SimulateEventType.PROGRAM_SELECTED, count=2)).triggered is False
        assert (await trigger.trigger_bulk_events(1, 2, 1, 2)).triggered is False
        assert (await trigger.trigger_condition(1)).triggered is False

    def test_event_correlation_reads_entity_id_and_origin_id(self):
        from specification_tests.test_events import _event_entity_ids

        event = SimpleNamespace(
            AssociatedEntities=[
                SimpleNamespace(EntityId="Tool-1", EntityOriginId=""),
                SimpleNamespace(EntityId="Process-1", EntityOriginId="Origin-1"),
            ]
        )
        assert _event_entity_ids([event]) == {"tool-1", "process-1", "origin-1"}

    @pytest.mark.asyncio
    async def test_disable_event_action_unconditionally_restores_tool_enabled(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {"allowed_methods": ["EnableAsset"]},
                    "extension_fields": {"allow_disable_asset": True},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        trigger._set_tool_enabled = AsyncMock(side_effect=[True, True])
        trigger._read_tool_enabled = AsyncMock(return_value=True)

        outcome = await trigger.trigger_asset_enable_event(False)

        assert outcome.triggered is True
        assert outcome.expected_event_entity_ids == ("Tool-1",)
        assert trigger._set_tool_enabled.await_args_list[0].args == ("Tool-1", False)
        assert trigger._set_tool_enabled.await_args_list[1].args == ("Tool-1", True)

    @pytest.mark.asyncio
    async def test_asset_event_action_enforces_permissions_and_reports_restore_failure(self):
        unauthorized = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            build_execution_profile({"schema_version": 1}),
        )
        assert (await unauthorized.trigger_asset_enable_event(True)).triggered is False

        allowed = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {"allowed_methods": ["EnableAsset"]},
                },
            }
        )
        no_disable = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, allowed)
        assert (await no_disable.trigger_asset_enable_event(False)).triggered is False

        restore_failure = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, allowed)
        restore_failure._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        restore_failure._set_tool_enabled = AsyncMock(side_effect=[True, False])
        outcome = await restore_failure.trigger_asset_enable_event(True)
        assert outcome.triggered is False
        assert "CRITICAL" in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_select_process_event_uses_discovered_current_process(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"allow_discovered_processes": True},
                "cu_execution": {
                    "state_changing_methods": {"allowed_methods": ["SelectJoiningProcess"]},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        process = MagicMock(JoiningProcessId="Current-1")
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        trigger._choose_joining_process = MagicMock(return_value=process)
        trigger._select_joining_process = AsyncMock(return_value=True)

        outcome = await trigger.trigger_select_process_event()

        assert outcome.triggered is True
        assert outcome.joining_process_id == "Current-1"
        assert outcome.expected_event_entity_ids == ("Current-1",)
        trigger._get_joining_process_list.return_value = []
        trigger._choose_joining_process.return_value = None
        assert (await trigger.trigger_select_process_event()).triggered is False
        assert (
            await StartSelectedJoiningResultTrigger(
                MagicMock(),
                MagicMock(),
                2,
                build_execution_profile({"schema_version": 1}),
            ).trigger_select_process_event()
        ).triggered is False

    @pytest.mark.asyncio
    async def test_counter_effect_correlates_intervention_with_partial_affected_result(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "IncrementJoiningProcessCounter"],
                    },
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "count": 1,
                            "process_policy": "exact_match",
                            "joining_process_id": "Job-1",
                            "expected_result_classification": "batch",
                        }
                    ],
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            profile,
            ns_ijt=2,
            subscription_client=MagicMock(),
        )
        process = MagicMock(JoiningProcessId="Job-1")
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._make_process_identification = MagicMock(return_value=MagicMock())
        intervention = SimpleNamespace(
            ResultMetaData=SimpleNamespace(
                Classification=ResultClassification.INTERVENTION_RESULT,
                ResultId="intervention-1",
                AssociatedEntities=[SimpleNamespace(EntityId="Tool-1"), SimpleNamespace(EntityId="Job-1")],
                IsPartial=False,
                ResultState=1,
            ),
            ResultContent=[],
            References=[],
        )
        intervention_reference = SimpleNamespace(
            ResultMetaData=SimpleNamespace(ResultId="intervention-1"),
        )
        partial_batch = SimpleNamespace(
            ResultMetaData=SimpleNamespace(
                Classification=ResultClassification.BATCH_RESULT,
                ResultId="batch-1",
                AssociatedEntities=[SimpleNamespace(EntityId="Tool-1"), SimpleNamespace(EntityId="Job-1")],
                IsPartial=True,
                ResultState=2,
            ),
            ResultContent=[intervention_reference],
            References=[],
        )
        capture = ResultEventCapture(all_results=(partial_batch, intervention))
        collector = MagicMock()
        collector.__aenter__ = AsyncMock(return_value=collector)
        collector.__aexit__ = AsyncMock(return_value=None)

        async def collect_evidence(predicate, _timeout):
            assert predicate(capture.all_results) is True
            return capture

        collector.collect_evidence = AsyncMock(side_effect=collect_evidence)

        with (
            patch("helpers.result_collector.ResultCollector", return_value=collector) as collector_type,
            patch(
                "helpers.method_caller.find_and_call_method",
                new=AsyncMock(return_value=MethodCallResult(success=True)),
            ),
        ):
            outcome = await trigger.trigger_counter_effect()

        assert outcome.triggered is True
        assert outcome.results_confirmed == 2
        collector_type.assert_called_once()
        collector.collect_evidence.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_counter_effect_can_match_selection_name_and_pass_it_to_method(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "IncrementJoiningProcessCounter"],
                    },
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "match_by": "selection_name",
                            "selection_name": "SequenceIndex_1",
                            "identifier_strategy": "id_with_selection_name",
                        }
                    ],
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            profile,
            ns_ijt=2,
            subscription_client=MagicMock(),
        )
        process = SimpleNamespace(
            JoiningProcessId="Current-Job-1",
            AssociatedEntities=[SimpleNamespace(Name="SelectionName", EntityId="SequenceIndex_1")],
        )
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._make_process_identification = MagicMock(return_value=MagicMock())

        collector = MagicMock()
        collector.__aenter__ = AsyncMock(return_value=collector)
        collector.__aexit__ = AsyncMock(return_value=None)
        capture = ResultEventCapture(
            all_results=(
                SimpleNamespace(
                    ResultMetaData=SimpleNamespace(
                        Classification=ResultClassification.INTERVENTION_RESULT,
                        ResultId="intervention-1",
                        AssociatedEntities=[
                            SimpleNamespace(EntityId="Tool-1"),
                            SimpleNamespace(EntityId="Current-Job-1"),
                        ],
                        IsPartial=False,
                        ResultState=1,
                    ),
                    ResultContent=[],
                    References=[],
                ),
            )
        )
        collector.collect_evidence = AsyncMock(return_value=capture)

        with (
            patch("helpers.result_collector.ResultCollector", return_value=collector),
            patch(
                "helpers.method_caller.find_and_call_method",
                new=AsyncMock(return_value=MethodCallResult(success=True)),
            ),
        ):
            outcome = await trigger.trigger_counter_effect()

        assert outcome.triggered is True
        trigger._select_joining_process.assert_awaited_once_with(
            trigger._get_joining_process_management.return_value,
            process,
            "Tool-1",
            identifier_strategy="id_with_selection_name",
            selection_name="SequenceIndex_1",
        )
        trigger._make_process_identification.assert_called_once_with(
            process,
            identifier_strategy="id_with_selection_name",
            selection_name="SequenceIndex_1",
        )

    @pytest.mark.asyncio
    async def test_counter_effect_rejects_ambiguous_exact_selector_before_mutation(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "IncrementJoiningProcessCounter"],
                    },
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "match_by": "selection_name",
                            "selection_name": "SequenceIndex_1",
                        }
                    ],
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            profile,
            ns_ijt=2,
            subscription_client=MagicMock(),
        )
        matching_process = lambda process_id: SimpleNamespace(
            JoiningProcessId=process_id,
            AssociatedEntities=[SimpleNamespace(Name="SelectionName", EntityId="SequenceIndex_1")],
        )
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        trigger._get_joining_process_list = AsyncMock(
            return_value=[matching_process("Job-1"), matching_process("Job-2")]
        )
        trigger._select_joining_process = AsyncMock()

        outcome = await trigger.trigger_counter_effect()

        assert outcome.triggered is False
        assert "matched 2 current processes" in (outcome.skip_reason or "")
        trigger._select_joining_process.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_counter_effect_rechecks_workflow_approval_at_runtime(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["IncrementJoiningProcessCounter"],
                    },
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "joining_process_id": "Job-1",
                        }
                    ],
                },
            }
        )
        object.__setattr__(profile.workflow_execution, "approved_workflows", ())
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)

        outcome = await trigger.trigger_counter_effect()

        assert outcome.triggered is False
        assert "not approved at runtime" in str(outcome.skip_reason)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("intervention_id", ["intervention-1", ""])
    async def test_counter_effect_rejects_unrelated_affected_result(self, intervention_id):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "IncrementJoiningProcessCounter"],
                    },
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "count": 1,
                            "process_policy": "exact_match",
                            "joining_process_id": "Job-1",
                            "expected_result_classification": "batch",
                        }
                    ],
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            profile,
            ns_ijt=2,
            subscription_client=MagicMock(),
        )
        process = MagicMock(JoiningProcessId="Job-1")
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._make_process_identification = MagicMock(return_value=MagicMock())
        intervention = SimpleNamespace(
            ResultMetaData=SimpleNamespace(
                Classification=ResultClassification.INTERVENTION_RESULT,
                ResultId=intervention_id,
                AssociatedEntities=[SimpleNamespace(EntityId="Tool-1"), SimpleNamespace(EntityId="Job-1")],
                IsPartial=False,
                ResultState=1,
            ),
            ResultContent=[],
            References=[],
        )
        unrelated_batch = SimpleNamespace(
            ResultMetaData=SimpleNamespace(
                Classification=ResultClassification.BATCH_RESULT,
                ResultId="batch-1",
                AssociatedEntities=[SimpleNamespace(EntityId="Tool-1"), SimpleNamespace(EntityId="Job-1")],
                IsPartial=False,
                ResultState=1,
            ),
            ResultContent=[],
            References=[SimpleNamespace(ResultId="another-intervention")],
        )
        capture = ResultEventCapture(
            all_results=(intervention, unrelated_batch),
            timed_out=True,
        )
        collector = MagicMock()
        collector.__aenter__ = AsyncMock(return_value=collector)
        collector.__aexit__ = AsyncMock(return_value=None)
        collector.collect_evidence = AsyncMock(return_value=capture)

        with (
            patch("helpers.result_collector.ResultCollector", return_value=collector),
            patch(
                "helpers.method_caller.find_and_call_method",
                new=AsyncMock(return_value=MethodCallResult(success=True)),
            ),
        ):
            outcome = await trigger.trigger_counter_effect()

        assert outcome.triggered is False
        assert (
            "referencing the observed InterventionResult" if intervention_id else "no complete InterventionResult"
        ) in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("capture", "expected_message"),
        [
            (ResultEventCapture(all_results=(), timed_out=True), "no complete InterventionResult"),
            (
                ResultEventCapture(
                    all_results=(
                        SimpleNamespace(
                            ResultMetaData=SimpleNamespace(
                                Classification=ResultClassification.INTERVENTION_RESULT,
                                ResultId="unattributed-intervention",
                                IsPartial=False,
                                ResultState=1,
                                AssociatedEntities=[
                                    SimpleNamespace(EntityId="VirtualStation-1", EntityType=41),
                                    SimpleNamespace(EntityId="Job-1", EntityType=28),
                                ],
                            ),
                            ResultContent=[],
                            References=[],
                        ),
                    ),
                    timed_out=True,
                ),
                "received complete InterventionResult",
            ),
            (
                ResultEventCapture(
                    all_results=(
                        SimpleNamespace(
                            ResultMetaData=SimpleNamespace(
                                Classification=ResultClassification.INTERVENTION_RESULT,
                                ResultId="intervention-1",
                                IsPartial=False,
                                ResultState=1,
                            ),
                            ResultContent=[],
                            References=[],
                        ),
                    ),
                    queue_overflow_count=1,
                ),
                "were dropped",
            ),
        ],
    )
    async def test_counter_effect_rejects_missing_or_lossy_intervention_evidence(self, capture, expected_message):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "IncrementJoiningProcessCounter"],
                    },
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "joining_process_id": "Job-1",
                        }
                    ],
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            profile,
            ns_ijt=2,
            subscription_client=MagicMock(),
        )
        process = MagicMock(JoiningProcessId="Job-1")
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._make_process_identification = MagicMock(return_value=MagicMock())
        collector = MagicMock()
        collector.__aenter__ = AsyncMock(return_value=collector)
        collector.__aexit__ = AsyncMock(return_value=None)
        collector.collect_evidence = AsyncMock(return_value=capture)

        with (
            patch("helpers.result_collector.ResultCollector", return_value=collector),
            patch(
                "helpers.method_caller.find_and_call_method",
                new=AsyncMock(return_value=MethodCallResult(success=True)),
            ) as call_method,
        ):
            outcome = await trigger.trigger_counter_effect()
            repeated = await trigger.trigger_counter_effect()

        assert outcome.triggered is False
        assert expected_message in (outcome.skip_reason or "")
        assert repeated.triggered is False
        assert call_method.await_count == 1
        if expected_message == "received complete InterventionResult":
            assert outcome.reason_code == "counter_result_context_mismatch"
            assert repeated.reason_code == outcome.reason_code
            assert "unattributed-intervention" in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_counter_effect_without_parent_expectation_requires_only_intervention(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "IncrementJoiningProcessCounter"],
                    },
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "joining_process_id": "Job-1",
                        }
                    ],
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            profile,
            ns_ijt=2,
            subscription_client=MagicMock(),
        )
        process = MagicMock(JoiningProcessId="Job-1")
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._make_process_identification = MagicMock(return_value=MagicMock())
        intervention = SimpleNamespace(
            ResultMetaData=SimpleNamespace(
                Classification=ResultClassification.INTERVENTION_RESULT,
                ResultId="owned-intervention",
                AssociatedEntities=[SimpleNamespace(EntityId="Tool-1"), SimpleNamespace(EntityId="Job-1")],
                IsPartial=False,
                ResultState=1,
            ),
            ResultContent=[],
            References=[],
        )
        capture = ResultEventCapture(all_results=(intervention,))
        collector = MagicMock()
        collector.__aenter__ = AsyncMock(return_value=collector)
        collector.__aexit__ = AsyncMock(return_value=None)

        async def collect_evidence(predicate, _timeout):
            assert predicate(capture.all_results) is True
            return capture

        collector.collect_evidence = AsyncMock(side_effect=collect_evidence)

        with (
            patch("helpers.result_collector.ResultCollector", return_value=collector),
            patch(
                "helpers.method_caller.find_and_call_method",
                new=AsyncMock(return_value=MethodCallResult(success=True)),
            ),
        ):
            outcome = await trigger.trigger_counter_effect()

        assert outcome.triggered is True
        assert outcome.results_confirmed == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure_stage", ["missing_process", "selection", "identification", "method"])
    async def test_counter_effect_reports_pre_evidence_failures(self, failure_stage):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "IncrementJoiningProcessCounter"],
                    },
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "joining_process_id": "Job-1",
                        }
                    ],
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            profile,
            ns_ijt=2,
            subscription_client=MagicMock(),
        )
        process = MagicMock(JoiningProcessId="Job-1")
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="Tool-1")
        trigger._get_joining_process_list = AsyncMock(
            return_value=[] if failure_stage == "missing_process" else [process]
        )
        trigger._select_joining_process = AsyncMock(return_value=failure_stage != "selection")
        trigger._make_process_identification = MagicMock(
            return_value=None if failure_stage == "identification" else MagicMock()
        )
        collector = MagicMock()
        collector.__aenter__ = AsyncMock(return_value=collector)
        collector.__aexit__ = AsyncMock(return_value=None)

        with (
            patch("helpers.result_collector.ResultCollector", return_value=collector),
            patch(
                "helpers.method_caller.find_and_call_method",
                new=AsyncMock(
                    return_value=MethodCallResult(
                        success=failure_stage != "method",
                        error="counter failed",
                    )
                ),
            ),
        ):
            outcome = await trigger.trigger_counter_effect()

        assert outcome.triggered is False
        expected = {
            "missing_process": "matched 0 current processes",
            "selection": "SelectJoiningProcess failed",
            "identification": "IdentificationDataType is unavailable",
            "method": "IncrementJoiningProcessCounter failed",
        }
        assert expected[failure_stage] in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_counter_effect_rejects_missing_scenario_and_subscription(self):
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            build_execution_profile({"schema_version": 1}),
        )
        assert (await trigger.trigger_counter_effect()).triggered is False

        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["IncrementJoiningProcessCounter"],
                    },
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "joining_process_id": "Job-1",
                        }
                    ],
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        assert (await trigger.trigger_counter_effect()).triggered is False

    @pytest.mark.asyncio
    async def test_counter_effect_rejects_unauthorized_method_before_controller_access(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "cu_execution": {
                    "counter_effects": [
                        {
                            "method": "IncrementJoiningProcessCounter",
                            "joining_process_id": "Job-1",
                        }
                    ],
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        trigger._get_joining_process_management = AsyncMock()

        outcome = await trigger.trigger_counter_effect()

        assert outcome.triggered is False
        assert "not authorized" in (outcome.skip_reason or "")
        trigger._get_joining_process_management.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_event_adapter_routes_identifier_workflow_and_factory(self):
        from helpers.namespaces import SimulateEventType

        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {
                    "event": {
                        "mode": "workflow_actions",
                        "actions": {"identifiers_event": "text_identifier_round_trip"},
                    }
                },
            }
        )
        trigger = make_target_server_event_trigger(
            profile,
            client=MagicMock(),
            joining_system_node=MagicMock(),
            ns_app=2,
        )
        assert isinstance(trigger, WorkflowActionEventTrigger)
        trigger._driver.run_identifier_round_trip = AsyncMock(return_value=TriggerOutcome(triggered=True))
        outcome = await trigger.trigger_event(SimulateEventType.RECEIVED_IDENTIFIER)
        assert outcome.triggered is True
        trigger._driver.run_identifier_round_trip.assert_awaited_once_with(structured=False)

        invalid_profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {
                    "event": {
                        "mode": "workflow_actions",
                        "actions": {},
                    }
                },
            }
        )
        invalid = WorkflowActionEventTrigger(MagicMock(), MagicMock(), 2, invalid_profile)
        assert (await invalid.trigger_event(SimulateEventType.RECEIVED_IDENTIFIER)).triggered is False

        assert (await invalid.trigger_event(SimulateEventType.PROGRAM_SELECTED)).triggered is False

    def test_target_server_fields_set(self):
        o = TargetServerTriggerOutcome(
            triggered=True,
            trigger_mode="start_selected_joining",
            product_instance_uri="urn:tool:1",
            joining_process_id="PROG01",
            operation_count=1,
        )
        assert o.triggered is True
        assert o.trigger_mode == "start_selected_joining"
        assert o.product_instance_uri == "urn:tool:1"
        assert o.joining_process_id == "PROG01"
        assert o.operation_count == 1


# ---------------------------------------------------------------------------
# ManualResultTrigger
# ---------------------------------------------------------------------------


class TestManualResultTrigger:
    @pytest.fixture
    def profile(self):
        return build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"result": {"mode": "manual_trigger", "timeout_seconds": 90}},
            }
        )

    @pytest.fixture
    def trigger(self, profile):
        return ManualResultTrigger(profile)

    def test_is_simulator_false(self, trigger):
        assert trigger.is_simulator is False

    async def test_trigger_single_returns_not_triggered(self, trigger):
        outcome = await trigger.trigger_single(1)
        assert outcome.triggered is False
        assert outcome.skip_reason is not None
        assert "manual" in outcome.skip_reason.lower() or "trigger" in outcome.skip_reason.lower()

    async def test_trigger_batch_or_sync_not_triggered(self, trigger):
        outcome = await trigger.trigger_batch_or_sync(2, num_children=3)
        assert outcome.triggered is False

    async def test_trigger_job_not_triggered(self, trigger):
        outcome = await trigger.trigger_job()
        assert outcome.triggered is False

    async def test_trigger_bulk_results_not_triggered(self, trigger):
        outcome = await trigger.trigger_bulk_results(1, False, 0, 10)
        assert outcome.triggered is False

    async def test_skip_reason_includes_timeout(self, trigger):
        outcome = await trigger.trigger_single(1)
        assert "90" in outcome.skip_reason or "manual" in outcome.skip_reason.lower()

    @pytest.mark.parametrize(
        "tty,no_color,force_color",
        [(False, False, False), (True, False, False), (True, True, False), (False, False, True), (False, True, True)],
    )
    async def test_guided_manual_actuator_prompts_without_calling_start_method(
        self, capsys, monkeypatch, tty, no_color, force_color
    ):
        from helpers.sut_manifest import build_preset

        profile = build_preset("manual_trigger").to_execution_profile()
        jpm = MagicMock()
        trigger = ManualResultTrigger(
            profile,
            allow_waiting=True,
            client=MagicMock(),
            joining_system_node=MagicMock(),
            ns_app=1,
            subscription_client=MagicMock(),
        )
        trigger._current_tool_piu = "urn:example:tool:1"
        trigger._current_process_id = "PROGRAM-7"
        trigger._manual_process_name = "Joining program"
        trigger._manual_operation_index = 2
        trigger._manual_operation_limit = 3
        trigger._manual_expected_classification = ResultClassification.BATCH_RESULT
        trigger._manual_process_classification = ResultClassification.JOB_RESULT
        monkeypatch.setattr("sys.stdout.isatty", lambda: tty)
        if no_color:
            monkeypatch.setenv("NO_COLOR", "1")
        else:
            monkeypatch.delenv("NO_COLOR", raising=False)
        if force_color:
            monkeypatch.setenv("FORCE_COLOR", "1")
        else:
            monkeypatch.delenv("FORCE_COLOR", raising=False)

        assert await trigger._start_selected_joining(jpm, "urn:example:tool:1", False) is True

        prompt = capsys.readouterr().out
        heading = "ACTION REQUIRED: PRESS TOOL TRIGGER NOW - ONCE"
        assert prompt.index(heading) < prompt.index("Prompt:") < prompt.index("Diagnostic details:")
        assert prompt.index("Complete ONE tightening") < prompt.index("Diagnostic details:")
        assert "Complete ONE tightening, then RELEASE the trigger." in prompt
        assert "Do NOT tighten again until a NEW numbered ACTION REQUIRED prompt." in prompt
        assert "Result deadline: 60 seconds" in prompt
        if (tty or force_color) and not no_color:
            assert prompt.count("\x1b[") == 2
            assert f"\x1b[1;33m  {heading}\x1b[0m" in prompt
        else:
            assert "\x1b[" not in prompt
        assert "Prompt: 2 | Safety limit: 3 (NOT a tightening target)" in prompt
        assert "Tool PIU: urn:example:tool:1" in prompt
        assert "Joining process: Joining program [PROGRAM-7]" in prompt
        assert "expected evidence: batch" in prompt.lower()
        assert "terminal classification: job" in prompt.lower()
        assert "Ctrl+C stops the run." in prompt
        jpm.call_method.assert_not_called()
        assert trigger.active_result_timeout_s <= 60

    @pytest.mark.parametrize("kind", ["operation", "terminal", "timeout", "overflow", "unconfirmed"])
    async def test_manual_result_feedback_reports_only_confirmed_operations(self, trigger, kind, capsys, monkeypatch):
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.delenv("NO_COLOR", raising=False)
        trigger._manual_operation_index = 3
        trigger._manual_operation_deadline = time.monotonic() + 60
        outcome = CorrelatedOperationOutcome(
            operation_confirmed=kind in {"operation", "terminal", "overflow"},
            operation_result=SimpleNamespace(ResultId="owned-single") if kind == "operation" else None,
            terminal_result=SimpleNamespace(ResultId="parent") if kind == "terminal" else None,
            timed_out=kind == "timeout",
            queue_overflow_count=1 if kind == "overflow" else 0,
        )
        observed = await trigger._observe_manual_operation(AsyncMock(return_value=outcome)())

        assert observed is outcome
        feedback = capsys.readouterr().out
        assert "\x1b[1;36m" in feedback
        assert "WAITING FOR RESULT - Prompt 3" in feedback
        assert "Do NOT repeat it." in feedback
        if kind == "operation":
            assert "\x1b[1;32m" in feedback
            assert "Prompt 3 tightening confirmed." in feedback
        elif kind == "terminal":
            assert "PROCESS RESULT RECEIVED" in feedback
            assert "tightening confirmed." not in feedback
        else:
            assert "\x1b[1;31m" in feedback
            assert "result is UNCONFIRMED. DO NOT TIGHTEN again." in feedback
            assert "RESULT RECEIVED" not in feedback

    async def test_manual_result_waiting_status_repeats_until_evidence_then_stops(self, trigger, capsys, monkeypatch):
        monkeypatch.setattr("helpers.target_server_triggers._MANUAL_WAIT_STATUS_INTERVAL_S", 0.001)
        trigger._manual_operation_deadline = time.monotonic() + 60
        seen_second_status = asyncio.Event()
        statuses = []
        write = trigger._write_manual_status

        def record_status(text, colour):
            write(text, colour)
            statuses.append(text)
            if sum(status.startswith("WAITING FOR RESULT") for status in statuses) == 2:
                seen_second_status.set()

        monkeypatch.setattr(trigger, "_write_manual_status", record_status)

        async def observation():
            await asyncio.wait_for(seen_second_status.wait(), timeout=1)
            return CorrelatedOperationOutcome(
                operation_confirmed=True, operation_result=SimpleNamespace(ResultId="owned-single")
            )

        await trigger._observe_manual_operation(observation())
        status_count = len(statuses)
        await asyncio.sleep(0.01)

        assert len(statuses) == status_count
        assert capsys.readouterr().out.count("WAITING FOR RESULT") == 2
        assert statuses[-1].startswith("RESULT RECEIVED")

    @pytest.mark.parametrize("error", [asyncio.CancelledError, RuntimeError])
    async def test_manual_result_status_task_is_cancelled_when_collection_fails(
        self, trigger, error, capsys, monkeypatch
    ):
        trigger._manual_operation_deadline = time.monotonic() + 60
        tasks = []
        create_task = asyncio.create_task

        def record_task(coroutine):
            task = create_task(coroutine)
            tasks.append(task)
            return task

        monkeypatch.setattr(asyncio, "create_task", record_task)
        with pytest.raises(error):
            await trigger._observe_manual_operation(AsyncMock(side_effect=error("collection interrupted"))())

        assert len(tasks) == 1
        assert tasks[0].done()
        assert tasks[0].cancelled()
        assert "RESULT RECEIVED" not in capsys.readouterr().out

    @pytest.mark.parametrize("non_manual", [False, True])
    async def test_operation_feedback_is_absent_without_a_physical_prompt(self, trigger, non_manual, capsys):
        if non_manual:
            trigger._profile = build_execution_profile(
                {"schema_version": 1, "triggers": {"result": {"mode": "start_selected_joining"}}}
            )
            trigger._manual_operation_deadline = time.monotonic() + 60
        outcome = CorrelatedOperationOutcome(operation_confirmed=True)

        assert await trigger._observe_manual_operation(AsyncMock(return_value=outcome)()) is outcome
        assert capsys.readouterr().out == ""

    def test_completed_manual_workflow_reports_no_further_action(self, trigger, capsys):
        trigger._manual_prompted = True
        stop = MagicMock()
        trigger._manual_stop_callback = stop

        trigger._stop_manual_workflow(TargetServerTriggerOutcome(triggered=True))

        assert "WORKFLOW COMPLETE - No tightening needed." in capsys.readouterr().out
        stop.assert_not_called()

    def test_manual_outcomes_never_claim_start_selected_joining(self, trigger):
        outcome = trigger._normalize_workflow_outcome(
            TargetServerTriggerOutcome(
                triggered=False,
                method="StartSelectedJoining",
                trigger_mode="start_selected_joining",
                mutation_attempted=True,
                reason_code="operation_evidence_timeout",
                execution_outcome="inconclusive",
            )
        )

        assert outcome.trigger_mode == "manual_trigger"
        assert outcome.method == "ManualOperatorTrigger"
        assert outcome.reason_code == "manual_trigger_timeout"

    async def test_unconfirmed_manual_operation_stops_after_shared_workflow_returns(self):
        from helpers.sut_manifest import build_preset

        profile = build_preset("manual_trigger").to_execution_profile()
        observed = []
        trigger = ManualResultTrigger(
            profile,
            allow_waiting=True,
            manual_stop_callback=lambda outcome, _fail_active_test: observed.append(outcome),
        )
        outcome = TargetServerTriggerOutcome(
            triggered=False,
            method="StartSelectedJoining",
            trigger_mode="start_selected_joining",
            mutation_attempted=True,
            execution_outcome="inconclusive",
            reason_code="operation_evidence_timeout",
            skip_reason="No fresh correlated result arrived.",
        )
        trigger._run_workflow = AsyncMock(return_value=outcome)

        returned = await trigger.trigger_single(1)

        assert isinstance(returned, TargetServerTriggerOutcome)
        assert returned.reason_code == "manual_trigger_timeout"
        assert returned.method == "ManualOperatorTrigger"
        assert observed == [returned]

    async def test_keyboard_interrupt_is_re_raised_without_failing_the_active_test(self):
        from helpers.sut_manifest import build_preset

        profile = build_preset("manual_trigger").to_execution_profile()
        observed = []
        trigger = ManualResultTrigger(
            profile,
            allow_waiting=True,
            manual_stop_callback=lambda outcome, fail_active_test: observed.append((outcome, fail_active_test)),
        )

        async def interrupt_after_prompt(*args, **kwargs):
            trigger._manual_prompted = True
            raise KeyboardInterrupt

        trigger._run_workflow = AsyncMock(side_effect=interrupt_after_prompt)

        with pytest.raises(KeyboardInterrupt):
            await trigger.trigger_single(1)

        assert len(observed) == 1
        outcome, fail_active_test = observed[0]
        assert outcome.reason_code == "manual_trigger_aborted"
        assert fail_active_test is False


# ---------------------------------------------------------------------------
# ManualEventTrigger
# ---------------------------------------------------------------------------


class TestManualEventTrigger:
    @pytest.fixture
    def profile(self):
        return build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"event": {"mode": "manual_trigger", "timeout_seconds": 60}},
            }
        )

    @pytest.fixture
    def trigger(self, profile):
        return ManualEventTrigger(profile)

    def test_is_simulator_false(self, trigger):
        assert trigger.is_simulator is False

    async def test_trigger_event_not_triggered(self, trigger):
        outcome = await trigger.trigger_event(1)
        assert outcome.triggered is False
        assert outcome.skip_reason is not None

    async def test_trigger_bulk_events_not_triggered(self, trigger):
        outcome = await trigger.trigger_bulk_events(1, 5, 0, 5)
        assert outcome.triggered is False

    async def test_trigger_condition_not_triggered(self, trigger):
        outcome = await trigger.trigger_condition(1)
        assert outcome.triggered is False


# ---------------------------------------------------------------------------
# StartSelectedJoiningResultTrigger — isolated workflow tests with mocks
# ---------------------------------------------------------------------------


class TestStartSelectedJoiningResultTrigger:
    @pytest.fixture
    def profile(self):
        return build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"result": {"mode": "start_selected_joining", "timeout_seconds": 30}},
                "workflow_execution": {"allow_discovered_processes": True},
                "cu_execution": {
                    "state_changing_methods": {
                        "default_policy": "require_explicit_opt_in",
                        "allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"],
                    },
                    "default_timeout_seconds": 30,
                },
            }
        )

    @pytest.fixture
    def blocked_profile(self):
        """Profile that does NOT allow state-changing methods."""
        return build_default_profile()

    @pytest.fixture
    def mock_client(self):
        return MagicMock()

    @pytest.fixture
    def mock_joining_system(self):
        return MagicMock()

    def _make_trigger(self, profile, mock_client, mock_joining_system):
        return StartSelectedJoiningResultTrigger(
            client=mock_client,
            joining_system_node=mock_joining_system,
            ns_app=2,
            profile=profile,
        )

    def test_is_simulator_false(self, profile, mock_client, mock_joining_system):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        assert trigger.is_simulator is False

    async def test_resolve_tool_piu_calls_discovery_with_client_and_namespaces(
        self, profile, mock_client, mock_joining_system
    ):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        mock_client.get_namespace_index = AsyncMock(side_effect=[7, 5])
        read_piu = AsyncMock(return_value="urn:tool:discovered")

        with patch("helpers.node_discovery.read_tool_product_instance_uri", new=read_piu):
            piu = await trigger._resolve_tool_piu()

        assert piu == "urn:tool:discovered"
        read_piu.assert_awaited_once_with(mock_client, 7, 5, 2)

    async def test_resolve_tool_piu_uses_provided_namespace_indices(self, profile, mock_client, mock_joining_system):
        trigger = StartSelectedJoiningResultTrigger(
            client=mock_client,
            joining_system_node=mock_joining_system,
            ns_app=2,
            profile=profile,
            ns_ijt=7,
            ns_di=5,
        )
        read_piu = AsyncMock(return_value="urn:tool:provided-ns")

        with patch("helpers.node_discovery.read_tool_product_instance_uri", new=read_piu):
            piu = await trigger._resolve_tool_piu()

        assert piu == "urn:tool:provided-ns"
        mock_client.get_namespace_index.assert_not_called()
        read_piu.assert_awaited_once_with(mock_client, 7, 5, 2)

    async def test_resolve_tool_piu_returns_empty_on_discovery_failure(self, profile, mock_client, mock_joining_system):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        mock_client.get_namespace_index = AsyncMock(side_effect=RuntimeError("namespace unavailable"))

        assert await trigger._resolve_tool_piu() == ""

    async def test_joining_process_management_uses_ijt_namespace(self, profile, mock_client, mock_joining_system):
        trigger = StartSelectedJoiningResultTrigger(
            client=mock_client,
            joining_system_node=mock_joining_system,
            ns_app=2,
            profile=profile,
            ns_ijt=7,
            ns_di=5,
        )
        find_child = AsyncMock(return_value=MagicMock())

        with patch("helpers.node_discovery.find_child_by_browse_name", new=find_child):
            await trigger._get_joining_process_management()

        assert find_child.await_args is not None
        assert find_child.await_args.args[2] == 7

    async def test_enable_tool_calls_enable_asset_with_tool_piu(self, profile, mock_client, mock_joining_system):
        trigger = StartSelectedJoiningResultTrigger(
            client=mock_client,
            joining_system_node=mock_joining_system,
            ns_app=2,
            profile=profile,
            ns_ijt=7,
            ns_di=5,
        )
        find_child = AsyncMock(return_value=MagicMock())
        find_method_set = AsyncMock(return_value=MagicMock())
        call_result = MagicMock(success=True)
        call_method = AsyncMock(return_value=call_result)

        with (
            patch("helpers.node_discovery.find_child_by_browse_name", new=find_child),
            patch("helpers.node_discovery.find_method_set", new=find_method_set),
            patch("helpers.method_caller.find_and_call_method", new=call_method),
        ):
            assert await trigger._enable_tool("urn:tool:1") is True

        call_args = call_method.await_args
        assert call_args is not None
        assert call_args.args[1] == "EnableAsset"
        assert call_args.args[2] == 7
        assert call_args.args[3].Value == "urn:tool:1"
        assert call_args.args[4].Value is True

    async def test_ensure_tool_enabled_skips_call_when_live_state_is_true(
        self, profile, mock_client, mock_joining_system
    ):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        trigger._read_tool_enabled = AsyncMock(return_value=True)
        trigger._enable_tool = AsyncMock(return_value=True)

        assert await trigger._ensure_tool_enabled("urn:tool:1") is True

        trigger._read_tool_enabled.assert_awaited_once_with("urn:tool:1")
        trigger._enable_tool.assert_not_awaited()

    @pytest.mark.parametrize("enabled_state", [False, None])
    async def test_ensure_tool_enabled_calls_enable_when_needed(
        self, profile, mock_client, mock_joining_system, enabled_state
    ):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        trigger._read_tool_enabled = AsyncMock(side_effect=[enabled_state, True])
        trigger._enable_tool = AsyncMock(return_value=True)

        assert await trigger._ensure_tool_enabled("urn:tool:1") is True

        trigger._enable_tool.assert_awaited_once_with("urn:tool:1")

    async def test_ensure_tool_enabled_can_reassert_enablement(self, profile, mock_client, mock_joining_system):
        profile.cu_execution.extension_fields["enable_asset_policy"] = "always"
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        trigger._read_tool_enabled = AsyncMock(return_value=True)
        trigger._enable_tool = AsyncMock(return_value=True)

        assert await trigger._ensure_tool_enabled("urn:tool:1") is True

        trigger._read_tool_enabled.assert_awaited_once_with("urn:tool:1")
        trigger._enable_tool.assert_awaited_once_with("urn:tool:1")

    async def test_trigger_intervention_uses_tool_and_process_identification(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "selection": {"joining_process": {"policy": "exact_match", "joining_process_id": "process-1"}},
                "cu_execution": {
                    "state_changing_methods": {
                        "default_policy": "require_explicit_opt_in",
                        "allowed_methods": ["IncrementJoiningProcessCounter"],
                    },
                    "extension_fields": {"intervention_method": "IncrementJoiningProcessCounter"},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            client=mock_client,
            joining_system_node=mock_joining_system,
            ns_app=2,
            profile=profile,
            ns_ijt=7,
            subscription_client=MagicMock(),
        )
        process = MagicMock(
            JoiningProcessId="process-1",
            JoiningProcessOriginId="origin-1",
            AssociatedEntities=[],
        )
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        identification = MagicMock(
            JoiningProcessId="process-1",
            JoiningProcessOriginId="origin-1",
        )
        trigger._make_process_identification = MagicMock(return_value=identification)
        call_method = AsyncMock(return_value=MagicMock(success=True, output_list=[]))

        with (
            patch("helpers.method_caller.find_and_call_method", new=call_method),
            patch(
                "helpers.result_collector.ResultCollector",
                return_value=_intervention_collector("process-1", origin="origin-1"),
            ),
        ):
            outcome = await trigger._trigger_intervention()

        assert outcome.triggered is True
        assert outcome.method == "IncrementJoiningProcessCounter"
        args = call_method.await_args
        assert args is not None
        assert args.args[3].Value == "urn:tool:1"
        assert args.args[4].Value is identification
        assert args.args[5].Value == 1
        assert args.kwargs["target_server_authorized"] is True

    async def test_joining_process_methods_use_ijt_namespace(self, profile, mock_client, mock_joining_system):
        trigger = StartSelectedJoiningResultTrigger(
            client=mock_client,
            joining_system_node=mock_joining_system,
            ns_app=2,
            profile=profile,
            ns_ijt=7,
            ns_di=5,
        )
        call_result = MagicMock(success=True, output_list=[])
        call_method = AsyncMock(return_value=call_result)
        jpm = MagicMock()

        with (
            patch("asyncua.ua.JoiningProcessIdentificationDataType", create=True, return_value=MagicMock()),
            patch("helpers.method_caller.find_and_call_method", new=call_method),
        ):
            await trigger._get_joining_process_list(jpm, "urn:tool:1")
            await trigger._select_joining_process(jpm, MagicMock(), "urn:tool:1")
            await trigger._start_selected_joining(jpm, "urn:tool:1", False)

        assert [call.args[2] for call in call_method.await_args_list] == [7, 7, 7, 7]

    async def test_state_changing_not_allowed_returns_skip(self, blocked_profile, mock_client, mock_joining_system):
        trigger = self._make_trigger(blocked_profile, mock_client, mock_joining_system)
        outcome = await trigger.trigger_single(1)
        assert outcome.triggered is False
        assert "SelectJoiningProcess" in outcome.skip_reason

    async def test_no_jpm_node_returns_skip(self, profile, mock_client, mock_joining_system):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        with patch(
            "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_management",
            new=AsyncMock(return_value=None),
        ):
            outcome = await trigger.trigger_single(1)
            assert outcome.triggered is False
            assert "JoiningProcessManagement" in outcome.skip_reason

    async def test_empty_process_list_returns_skip(self, profile, mock_client, mock_joining_system):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        mock_jpm = MagicMock()
        with (
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_management",
                new=AsyncMock(return_value=mock_jpm),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._resolve_tool_piu",
                new=AsyncMock(return_value="urn:tool:1"),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_list",
                new=AsyncMock(return_value=[]),
            ),
        ):
            outcome = await trigger.trigger_single(1)
            assert outcome.triggered is False
            assert "GetJoiningProcessList" in outcome.skip_reason

    def test_exact_match_selects_process_by_current_model_fields(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "PROCESS-2",
                        "joining_process_origin_id": "ORIGIN-2",
                        "selection_name": "ProgramIndex_2",
                    }
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        first = MagicMock(
            JoiningProcessId="PROCESS-1",
            JoiningProcessOriginId="ORIGIN-1",
            AssociatedEntities=[],
        )
        selection_entity = MagicMock(Name="SelectionName", EntityId="ProgramIndex_2")
        second = MagicMock(
            JoiningProcessId="PROCESS-2",
            JoiningProcessOriginId="ORIGIN-2",
            AssociatedEntities=[selection_entity],
        )

        assert trigger._choose_joining_process([first, second]) is second

    def test_exact_match_prefers_process_id_over_selection_name(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "PROCESS-1",
                        "selection_name": "ProgramIndex_2",
                    }
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        process = MagicMock(
            JoiningProcessId="PROCESS-1",
            JoiningProcessOriginId="ORIGIN-1",
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="ProgramIndex_1")],
        )

        assert trigger._choose_joining_process([process]) is process

    def test_exact_match_process_id_takes_precedence_over_origin_id(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "PROCESS-1",
                        "joining_process_origin_id": "STALE-ORIGIN",
                    }
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        process = MagicMock(
            JoiningProcessId="PROCESS-1",
            JoiningProcessOriginId="CURRENT-ORIGIN",
            AssociatedEntities=[],
        )

        assert trigger._choose_joining_process([process]) is process

    def test_exact_match_does_not_fall_back_to_origin_when_process_id_is_stale(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "STALE-PROCESS",
                        "joining_process_origin_id": "ORIGIN-2",
                    }
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        process = MagicMock(
            JoiningProcessId="PROCESS-2",
            JoiningProcessOriginId="ORIGIN-2",
            AssociatedEntities=[],
        )

        assert trigger._choose_joining_process([process]) is None

    def test_name_only_exact_match_still_uses_advertised_selection_name(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "match_by": "selection_name",
                        "selection_name": "ProgramIndex_2",
                    }
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        process = MagicMock(
            JoiningProcessId="PROCESS-1",
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="ProgramIndex_2")],
        )

        assert trigger._choose_joining_process([process]) is process

    def test_process_selection_diagnostics_list_available_identifiers(self, profile, mock_client, mock_joining_system):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        process = MagicMock(
            JoiningProcessId="PROCESS-1",
            JoiningProcessOriginId="ORIGIN-1",
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="ProgramIndex_1")],
        )

        description = trigger._describe_joining_processes([process])

        assert description == "id='PROCESS-1', origin='ORIGIN-1', selection_name='ProgramIndex_1'"

    def test_process_identification_id_only_default_strategy(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "PROCESS-1",
                        "joining_process_origin_id": "ORIGIN-1",
                    }
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        process = MagicMock(
            JoiningProcessId="PROCESS-1",
            JoiningProcessOriginId="ORIGIN-1",
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="SequenceIndex_1")],
        )

        with patch(
            "asyncua.ua.JoiningProcessIdentificationDataType",
            create=True,
            return_value=MagicMock(),
        ):
            identification = trigger._make_process_identification(process)

        assert identification.JoiningProcessId == "PROCESS-1"
        assert identification.JoiningProcessOriginId == ""
        assert identification.SelectionName == ""

    def test_process_identification_id_with_origin_strategy(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "PROCESS-1",
                        "joining_process_origin_id": "ORIGIN-1",
                        "identifier_strategy": "id_with_origin",
                    }
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        process = MagicMock(
            JoiningProcessId="PROCESS-1",
            JoiningProcessOriginId="ORIGIN-1",
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="SequenceIndex_1")],
        )

        with patch(
            "asyncua.ua.JoiningProcessIdentificationDataType",
            create=True,
            return_value=MagicMock(),
        ):
            identification = trigger._make_process_identification(process)

        assert identification.JoiningProcessId == "PROCESS-1"
        assert identification.JoiningProcessOriginId == "ORIGIN-1"
        assert identification.SelectionName == ""

    def test_process_identification_id_with_selection_name_strategy(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "PROCESS-1",
                        "joining_process_origin_id": "ORIGIN-1",
                        "identifier_strategy": "id_with_selection_name",
                    }
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        process = MagicMock(
            JoiningProcessId="PROCESS-1",
            JoiningProcessOriginId="ORIGIN-1",
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="SequenceIndex_1")],
        )

        with patch(
            "asyncua.ua.JoiningProcessIdentificationDataType",
            create=True,
            return_value=MagicMock(),
        ):
            identification = trigger._make_process_identification(process)

        assert identification.JoiningProcessId == "PROCESS-1"
        assert identification.JoiningProcessOriginId == ""
        assert identification.SelectionName == "SequenceIndex_1"

    @pytest.mark.parametrize(
        ("names", "configured_name", "expected_name"),
        [
            (["Recipe-A"], "", "Recipe-A"),
            (["Recipe-A", "Recipe-B"], "Recipe-B", "Recipe-B"),
            ([], "", None),
            (["Recipe-A", "Recipe-B"], "", None),
            (["Recipe-A"], "Not-Advertised", None),
        ],
    )
    def test_selection_name_only_payload(self, mock_client, mock_joining_system, names, configured_name, expected_name):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "identifier_strategy": "selection_name_only",
                        "selection_name": configured_name,
                    }
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        process = MagicMock(
            JoiningProcessId="current-id",
            JoiningProcessOriginId="origin-id",
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId=name) for name in names],
        )
        with patch("asyncua.ua.JoiningProcessIdentificationDataType", create=True, return_value=MagicMock()):
            identification = trigger._make_process_identification(process)

        if expected_name is None:
            assert identification is None
        else:
            assert identification.JoiningProcessId == ""
            assert identification.JoiningProcessOriginId == ""
            assert identification.SelectionName == expected_name

    @pytest.mark.parametrize(
        ("match_count", "current_id", "expected"),
        [(0, "current-id", False), (1, "current-id", True), (2, "current-id", False), (1, "changed-id", False)],
    )
    async def test_selection_name_only_checks_unique_live_target_before_call(
        self, mock_client, mock_joining_system, match_count, current_id, expected
    ):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {"joining_process": {"identifier_strategy": "selection_name_only"}},
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        process = MagicMock(
            JoiningProcessId="current-id",
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="Recipe-A")],
        )
        current_process = MagicMock(
            JoiningProcessId=current_id,
            AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="Recipe-A")],
        )
        trigger._get_joining_process_list = AsyncMock(return_value=[current_process] * match_count)
        trigger._resolve_ijt_namespace_index = AsyncMock(return_value=7)
        call_method = AsyncMock(return_value=MagicMock(success=True, output_list=[]))
        with (
            patch("asyncua.ua.JoiningProcessIdentificationDataType", create=True, return_value=MagicMock()),
            patch("helpers.method_caller.find_and_call_method", new=call_method),
        ):
            selected = await trigger._select_joining_process(MagicMock(), process, "tool-piu")

        assert selected is expected
        assert call_method.await_count == (1 if expected else 0)

    def test_process_classification_extraction_helpers(self):
        from helpers.target_server_triggers import _process_classification

        assert _process_classification(None) is None

        # String digit classification
        p_str = MagicMock()
        p_str.JoiningProcessMetaData.Classification = "3"
        assert _process_classification(p_str) is JoiningProcessClassification.SYNC

        # Object with .value int
        class _EnumCls:
            value = 4

        p_enum = MagicMock()
        p_enum.JoiningProcessMetaData.Classification = _EnumCls()
        assert _process_classification(p_enum) is JoiningProcessClassification.BATCH

        # None classification
        p_none = MagicMock()
        p_none.JoiningProcessMetaData.Classification = None
        assert _process_classification(p_none) is None

        # Invalid string classification
        p_invalid = MagicMock()
        p_invalid.JoiningProcessMetaData.Classification = "invalid"
        assert _process_classification(p_invalid) is None

    def test_choose_joining_process_all_classification_types(self, profile, mock_client, mock_joining_system):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)

        p_prog = MagicMock(JoiningProcessId="PROG")
        p_prog.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM
        p_sync = MagicMock(JoiningProcessId="SYNC")
        p_sync.JoiningProcessMetaData.Classification = JoiningProcessClassification.SYNC
        p_batch = MagicMock(JoiningProcessId="BATCH")
        p_batch.JoiningProcessMetaData.Classification = JoiningProcessClassification.BATCH
        p_job = MagicMock(JoiningProcessId="JOB")
        p_job.JoiningProcessMetaData.Classification = JoiningProcessClassification.JOB

        procs = [p_prog, p_sync, p_batch, p_job]

        assert trigger._choose_joining_process(procs, "single") is p_prog
        assert trigger._choose_joining_process(procs, "sync") is p_sync
        assert trigger._choose_joining_process(procs, "batch") is p_batch
        assert trigger._choose_joining_process(procs, "job") is p_job
        assert trigger._choose_joining_process(procs, "nonexistent") is None

    def test_uncertain_domain_status_is_rejected_with_message(self, profile, mock_client, mock_joining_system):
        from asyncua import ua

        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        result = MethodCallResult(
            success=True,
            output=[ua.StatusCode(0x40000000), "tool is not ready"],
        )

        assert trigger._method_succeeded("StartSelectedJoining", result) is False
        assert "tool is not ready" in trigger._last_method_failure

    def test_uncertain_service_status_can_be_observed_for_intervention_evidence(
        self, profile, mock_client, mock_joining_system
    ):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        result = MethodCallResult(
            success=False,
            error=RuntimeError("Uncertain"),
            status_code=0x40000000,
        )

        assert (
            trigger._method_succeeded(
                "IncrementJoiningProcessCounter",
                result,
                observe_uncertain=True,
            )
            is True
        )

    @pytest.mark.parametrize(
        ("result", "expected"),
        [
            (MethodCallResult(success=False, error=RuntimeError("service failure")), False),
            (MethodCallResult(success=True), True),
            (MethodCallResult(success=True, output=[0, "ok"]), True),
            (MethodCallResult(success=True, output=["vendor-specific"]), True),
        ],
    )
    def test_method_success_handles_service_and_output_shapes(
        self, profile, mock_client, mock_joining_system, result, expected
    ):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)

        assert trigger._method_succeeded("ExampleMethod", result) is expected

    async def test_namespace_index_is_discovered_once(self, profile, mock_joining_system):
        client = MagicMock()
        client.get_namespace_index = AsyncMock(return_value=7)
        trigger = self._make_trigger(profile, client, mock_joining_system)

        assert await trigger._resolve_ijt_namespace_index() == 7
        assert await trigger._resolve_ijt_namespace_index() == 7
        client.get_namespace_index.assert_awaited_once()

    def test_operation_completion_requires_tool_and_process_identifiers(
        self, profile, mock_client, mock_joining_system
    ):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        result = MagicMock(
            ResultMetaData=MagicMock(
                AssociatedEntities=[
                    MagicMock(EntityId="urn:tool:1"),
                    MagicMock(EntityId="PROCESS-1"),
                ]
            )
        )

        assert trigger._result_matches_context(result, "urn:tool:1", "PROCESS-1") is True
        assert trigger._result_matches_context(result, "urn:tool:2", "PROCESS-1") is False
        assert trigger._result_matches_context(result, "urn:tool:1", "PROCESS-2") is False

    def test_result_matches_context_is_case_and_whitespace_insensitive(self, profile, mock_client, mock_joining_system):
        """OPC UA servers frequently return GUID identifiers in a different case
        than the profile/GetJoiningProcessList value; correlation must still hold."""
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        result = MagicMock(
            ResultMetaData=MagicMock(
                AssociatedEntities=[
                    MagicMock(EntityId="123E4567-E89B-12D3-A456-426614174000"),
                    MagicMock(EntityId="ABCDEF01-2345-6789-ABCD-EF0123456789"),
                ]
            )
        )
        assert (
            trigger._result_matches_context(
                result,
                " 123e4567-e89b-12d3-a456-426614174000 ",
                "abcdef01-2345-6789-abcd-ef0123456789",
            )
            is True
        )
        assert trigger._result_matches_context(result, "123e4567-e89b-12d3-a456-426614174000", "other") is False

    def test_result_matches_context_requires_process_id_and_origin_pair(
        self, profile, mock_client, mock_joining_system
    ):
        """Origin correlation must use EntityOriginId on the selected process entity."""
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        result = MagicMock(
            ResultMetaData=MagicMock(
                AssociatedEntities=[
                    MagicMock(EntityId="urn:tool:1"),
                    MagicMock(EntityId="PROCESS-1", EntityOriginId="origin-1"),
                ]
            )
        )
        assert trigger._result_matches_context(result, "urn:tool:1", "PROCESS-1") is True
        assert trigger._result_matches_context(result, "urn:tool:1", "PROCESS-1", "origin-1") is True
        assert trigger._result_matches_context(result, "urn:tool:1", "PROCESS-1", "other-origin") is False
        # Tool correlation is still mandatory.
        assert trigger._result_matches_context(result, "urn:tool:2", "PROCESS-1", "ORIGIN-1") is False

    def test_result_matches_context_without_configured_process_ids(self, profile, mock_client, mock_joining_system):
        """When no process identifier is configured only the Tool must correlate."""
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        result = MagicMock(ResultMetaData=MagicMock(AssociatedEntities=[MagicMock(EntityId="urn:tool:1")]))
        assert trigger._result_matches_context(result, "urn:tool:1", "") is True
        assert trigger._result_matches_context(result, "urn:tool:9", "") is False

    def test_intermediate_child_program_evidence_matches_tool_not_parent_job(
        self, profile, mock_client, mock_joining_system
    ):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        result = MagicMock(
            ResultMetaData=MagicMock(
                AssociatedEntities=[
                    MagicMock(EntityId="urn:tool:1"),
                    MagicMock(EntityId="ChildProgram_1"),
                ]
            )
        )

        assert trigger._result_matches_context(result, "urn:tool:1", "ParentJob_1") is False
        assert trigger._result_matches_tool_context(result, "urn:tool:1") is True

    async def test_observation_precondition_precedes_selection(self, profile, mock_client, mock_joining_system):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        mock_jpm = MagicMock()
        mock_process = MagicMock(
            JoiningProcessId="PROG01", JoiningProcessOriginId="", SelectionName="", AssociatedEntities=[]
        )
        mock_process.JoiningProcessMetaData = SimpleNamespace(Classification=2)
        with (
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_management",
                new=AsyncMock(return_value=mock_jpm),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._resolve_tool_piu",
                new=AsyncMock(return_value="urn:tool:1"),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_list",
                new=AsyncMock(return_value=[mock_process]),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._select_joining_process",
                new=AsyncMock(return_value=False),
            ),
        ):
            outcome = await trigger.trigger_single(1)
            assert outcome.triggered is False
            assert outcome.reason_code == "result_subscription_required"
            trigger._select_joining_process.assert_not_awaited()

    async def test_single_workflow_without_owned_observation_never_starts(
        self, profile, mock_client, mock_joining_system
    ):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        mock_jpm = MagicMock()
        mock_process = MagicMock()
        mock_process.JoiningProcessId = "PROG01"
        mock_process.JoiningProcessOriginId = "ORIGIN01"
        mock_process.JoiningProcessMetaData = SimpleNamespace(Classification=2)
        with (
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_management",
                new=AsyncMock(return_value=mock_jpm),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._resolve_tool_piu",
                new=AsyncMock(return_value="urn:tool:serial:1"),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_list",
                new=AsyncMock(return_value=[mock_process]),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._select_joining_process",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._start_selected_joining",
                new=AsyncMock(return_value=True),
            ),
        ):
            outcome = await trigger.trigger_single(1)
            assert outcome.triggered is False
            assert isinstance(outcome, TargetServerTriggerOutcome)
            assert outcome.trigger_mode == "start_selected_joining"
            assert outcome.product_instance_uri == "urn:tool:serial:1"
            assert outcome.operation_count == 0
            assert outcome.starts_issued == 0
            trigger._start_selected_joining.assert_not_awaited()
            assert outcome.results_confirmed == 0

    async def test_multi_operation_workflow_waits_for_correlated_completion(
        self, profile, mock_client, mock_joining_system
    ):
        subscription_client = MagicMock()
        trigger = StartSelectedJoiningResultTrigger(
            client=mock_client,
            joining_system_node=mock_joining_system,
            ns_app=2,
            profile=profile,
            ns_ijt=7,
            subscription_client=subscription_client,
        )
        mock_jpm = MagicMock()
        mock_process = MagicMock()
        mock_process.JoiningProcessId = "PROG01"
        mock_process.JoiningProcessOriginId = "ORIGIN01"
        mock_process.JoiningProcessMetaData = SimpleNamespace(Classification=4)
        completion_collector = MagicMock()
        completion_collector.__aenter__ = AsyncMock(return_value=completion_collector)
        completion_collector.__aexit__ = AsyncMock(return_value=None)
        completion_collector.discard_pending = MagicMock(return_value=0)
        completion_collector.collect_pending_terminal = MagicMock(return_value=None)
        terminal = SimpleNamespace(
            ResultMetaData=SimpleNamespace(
                Classification=3,
                IsPartial=False,
                ResultState=1,
                AssociatedEntities=[
                    SimpleNamespace(EntityId="urn:tool:serial:1", EntityOriginId=""),
                    SimpleNamespace(EntityId="PROG01", EntityOriginId="ORIGIN01"),
                ],
            )
        )
        final_operation = SimpleNamespace(
            ResultMetaData=SimpleNamespace(Classification=1, IsPartial=False, ResultState=1, ResultId="final-operation")
        )
        completion_collector.collect_correlated_operation_outcome = AsyncMock(
            side_effect=[
                CorrelatedOperationOutcome(operation_confirmed=True),
                CorrelatedOperationOutcome(
                    operation_confirmed=True, operation_result=final_operation, terminal_result=terminal
                ),
            ]
        )
        completion_collector.collect_progression = AsyncMock(
            return_value=ResultProgression(
                classification=3,
                final_result=terminal,
                all_results=(terminal,),
            )
        )

        with (
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_management",
                new=AsyncMock(return_value=mock_jpm),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._resolve_tool_piu",
                new=AsyncMock(return_value="urn:tool:serial:1"),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_list",
                new=AsyncMock(return_value=[mock_process]),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._select_joining_process",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._start_selected_joining",
                new=AsyncMock(return_value=True),
            ) as start,
            patch("helpers.result_collector.ResultCollector", return_value=completion_collector),
        ):
            outcome = await trigger._run_workflow(operation_count=2)

        assert outcome.triggered is True
        assert outcome.operation_count == 2
        assert outcome.starts_issued == 2
        assert outcome.results_confirmed == 2
        assert start.await_count == 2
        assert completion_collector.discard_pending.call_count == 1
        assert completion_collector.collect_correlated_operation_outcome.await_count == 2

    async def test_unconfirmed_operation_reports_starts_and_confirmations_separately(
        self, profile, mock_client, mock_joining_system
    ):
        """The second start is accepted but never confirmed by a correlated result:
        the outcome must say 2 starts issued, 1 result confirmed."""
        subscription_client = MagicMock()
        trigger = StartSelectedJoiningResultTrigger(
            client=mock_client,
            joining_system_node=mock_joining_system,
            ns_app=2,
            profile=profile,
            ns_ijt=7,
            subscription_client=subscription_client,
        )
        mock_process = MagicMock()
        mock_process.JoiningProcessId = "PROG01"
        mock_process.JoiningProcessOriginId = "ORIGIN01"
        mock_process.JoiningProcessMetaData = SimpleNamespace(Classification=4)
        completion_collector = MagicMock()
        completion_collector.__aenter__ = AsyncMock(return_value=completion_collector)
        completion_collector.__aexit__ = AsyncMock(return_value=None)
        completion_collector.discard_pending = MagicMock(return_value=0)
        completion_collector.collect_pending_terminal = MagicMock(return_value=None)
        completion_collector.collect_correlated_operation_outcome = AsyncMock(
            side_effect=[
                CorrelatedOperationOutcome(operation_confirmed=True),
                CorrelatedOperationOutcome(operation_confirmed=False, timed_out=True),
            ]
        )

        with (
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_management",
                new=AsyncMock(return_value=MagicMock()),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._resolve_tool_piu",
                new=AsyncMock(return_value="urn:tool:serial:1"),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_list",
                new=AsyncMock(return_value=[mock_process]),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._select_joining_process",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._start_selected_joining",
                new=AsyncMock(return_value=True),
            ),
            patch("helpers.result_collector.ResultCollector", return_value=completion_collector),
        ):
            outcome = await trigger._run_workflow(operation_count=2)

        assert outcome.triggered is False
        assert outcome.starts_issued == 2
        assert outcome.results_confirmed == 1
        assert outcome.operation_count == outcome.starts_issued

    async def test_failed_start_counts_neither_the_start_nor_a_result(self, profile, mock_client, mock_joining_system):
        subscription_client = MagicMock()
        trigger = StartSelectedJoiningResultTrigger(
            client=mock_client,
            joining_system_node=mock_joining_system,
            ns_app=2,
            profile=profile,
            ns_ijt=7,
            subscription_client=subscription_client,
        )
        mock_process = MagicMock()
        mock_process.JoiningProcessId = "PROG01"
        mock_process.JoiningProcessOriginId = "ORIGIN01"
        mock_process.JoiningProcessMetaData = SimpleNamespace(Classification=4)
        completion_collector = MagicMock()
        completion_collector.__aenter__ = AsyncMock(return_value=completion_collector)
        completion_collector.__aexit__ = AsyncMock(return_value=None)
        completion_collector.discard_pending = MagicMock(return_value=0)
        completion_collector.collect_pending_terminal = MagicMock(return_value=None)
        completion_collector.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=True)
        )

        with (
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_management",
                new=AsyncMock(return_value=MagicMock()),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._resolve_tool_piu",
                new=AsyncMock(return_value="urn:tool:serial:1"),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._get_joining_process_list",
                new=AsyncMock(return_value=[mock_process]),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._select_joining_process",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "helpers.target_server_triggers.StartSelectedJoiningResultTrigger._start_selected_joining",
                new=AsyncMock(side_effect=[True, False]),
            ),
            patch("helpers.result_collector.ResultCollector", return_value=completion_collector),
        ):
            outcome = await trigger._run_workflow(operation_count=2)

        assert outcome.triggered is False
        assert outcome.starts_issued == 1
        assert outcome.results_confirmed == 1
        assert outcome.operation_count == 1

    async def test_batch_workflow_selects_once_and_starts_configured_count(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"result": {"mode": "start_selected_joining", "timeout_seconds": 30}},
                "cu_execution": {
                    "state_changing_methods": {
                        "default_policy": "require_explicit_opt_in",
                        "allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"],
                    }
                },
                "workflow_execution": {
                    "max_start_invocations": 3,
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        trigger._run_workflow = AsyncMock(return_value=TargetServerTriggerOutcome(triggered=True, operation_count=3))

        outcome = await trigger.trigger_batch_or_sync(
            classification=ResultClassification.SYNC_RESULT,
            num_children=3,
        )

        trigger._run_workflow.assert_awaited_once_with(
            3,
            classification=ResultClassification.SYNC_RESULT,
        )
        assert outcome.operation_count == 3

    async def test_batch_workflow_respects_single_start_cap(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"result": {"mode": "start_selected_joining", "timeout_seconds": 30}},
                "cu_execution": {
                    "state_changing_methods": {
                        "default_policy": "require_explicit_opt_in",
                        "allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"],
                    }
                },
                "workflow_execution": {
                    "max_start_invocations": 1,
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        trigger._run_workflow = AsyncMock(return_value=TargetServerTriggerOutcome(triggered=True, operation_count=1))

        outcome = await trigger.trigger_batch_or_sync(
            classification=ResultClassification.BATCH_RESULT,
            num_children=1,
        )
        trigger._run_workflow.assert_awaited_once_with(
            1,
            classification=ResultClassification.BATCH_RESULT,
        )
        assert outcome.operation_count == 1

    async def test_job_workflow_uses_configured_operation_count(self, mock_client, mock_joining_system):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"result": {"mode": "start_selected_joining", "timeout_seconds": 30}},
                "cu_execution": {
                    "state_changing_methods": {
                        "default_policy": "require_explicit_opt_in",
                        "allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"],
                    }
                },
                "workflow_execution": {
                    "max_start_invocations": 6,
                },
            }
        )
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        trigger._run_workflow = AsyncMock(return_value=TargetServerTriggerOutcome(triggered=True, operation_count=6))

        outcome = await trigger.trigger_job()

        trigger._run_workflow.assert_awaited_once_with(
            6,
            classification=ResultClassification.JOB_RESULT,
        )
        assert outcome.operation_count == 6

    async def test_bulk_results_not_supported(self, profile, mock_client, mock_joining_system):
        trigger = self._make_trigger(profile, mock_client, mock_joining_system)
        outcome = await trigger.trigger_bulk_results(1, False, 0, 10)
        assert outcome.triggered is False
        assert "Bulk result generation is not supported" in outcome.skip_reason


# ---------------------------------------------------------------------------
# make_target_server_result_trigger factory
# ---------------------------------------------------------------------------


class TestMakeTargetServerResultTrigger:
    @pytest.fixture
    def mock_client(self):
        return MagicMock()

    @pytest.fixture
    def mock_js(self):
        return MagicMock()

    def test_start_selected_joining_mode_returns_correct_trigger(self, mock_client, mock_js):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"result": {"mode": "start_selected_joining"}},
            }
        )
        trigger = make_target_server_result_trigger(mock_client, mock_js, 2, profile)
        assert isinstance(trigger, StartSelectedJoiningResultTrigger)

    def test_start_selected_joining_receives_separate_subscription_client(self, mock_client, mock_js):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"result": {"mode": "start_selected_joining"}},
            }
        )
        subscription_client = MagicMock()

        trigger = make_target_server_result_trigger(
            mock_client,
            mock_js,
            2,
            profile,
            subscription_client=subscription_client,
        )

        assert isinstance(trigger, StartSelectedJoiningResultTrigger)
        assert trigger._subscription_client is subscription_client

    def test_manual_trigger_mode_returns_manual_trigger(self, mock_client, mock_js):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"result": {"mode": "manual_trigger"}},
            }
        )
        trigger = make_target_server_result_trigger(mock_client, mock_js, 2, profile)
        assert isinstance(trigger, ManualResultTrigger)

    def test_none_mode_returns_external_trigger(self, mock_client, mock_js):
        profile = build_default_profile()
        trigger = make_target_server_result_trigger(mock_client, mock_js, 2, profile)
        assert isinstance(trigger, ExternalResultTrigger)

    def test_observe_only_mode_returns_external_trigger(self, mock_client, mock_js):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"result": {"mode": "observe_only"}},
            }
        )
        trigger = make_target_server_result_trigger(mock_client, mock_js, 2, profile)
        assert isinstance(trigger, ExternalResultTrigger)

    def test_opcua_trigger_class_override(self, mock_client, mock_js):
        profile = build_default_profile()
        import os

        # Use SimulatorResultTrigger as the override target — it accepts (client, folder, ns_app)
        # which matches the args the factory passes to override classes.
        with patch.dict(
            os.environ,
            {"OPCUA_TRIGGER_CLASS": "helpers.trigger.SimulatorResultTrigger"},
        ):
            from helpers.trigger import SimulatorResultTrigger

            trigger = make_target_server_result_trigger(mock_client, mock_js, 2, profile)
            assert isinstance(trigger, SimulatorResultTrigger)


# ---------------------------------------------------------------------------
# make_target_server_event_trigger factory
# ---------------------------------------------------------------------------


class TestMakeTargetServerEventTrigger:
    def test_manual_trigger_mode_returns_manual(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"event": {"mode": "manual_trigger"}},
            }
        )
        trigger = make_target_server_event_trigger(profile)
        assert isinstance(trigger, ManualEventTrigger)

    def test_observe_only_mode_returns_external(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"event": {"mode": "observe_only"}},
            }
        )
        trigger = make_target_server_event_trigger(profile)
        assert isinstance(trigger, ExternalEventTrigger)

    def test_none_mode_returns_external(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {"event": {"mode": "none"}},
            }
        )
        trigger = make_target_server_event_trigger(profile)
        assert isinstance(trigger, ExternalEventTrigger)


# ---------------------------------------------------------------------------
# simulate_methods trigger mode (SUT manifest declaring simulator helpers)
# ---------------------------------------------------------------------------


def _simulate_profile(**modes):
    triggers = {kind: {"mode": mode} for kind, mode in modes.items()}
    return build_execution_profile({"schema_version": 1, "profile_name": "Sim SUT", "triggers": triggers})


class TestSimulateMethodsResultTrigger:
    @pytest.fixture
    def mock_client(self):
        return MagicMock()

    @pytest.fixture
    def mock_js(self):
        return MagicMock()

    def test_simulate_methods_returns_the_existing_simulator_trigger(self, mock_client, mock_js):
        folder = MagicMock()
        trigger = make_target_server_result_trigger(
            mock_client,
            mock_js,
            2,
            _simulate_profile(result="simulate_methods"),
            simulate_results_folder=folder,
        )
        assert isinstance(trigger, SimulatorResultTrigger)
        assert trigger.is_simulator is True

    def test_missing_helper_folder_is_a_configuration_error(self, mock_client, mock_js):
        with pytest.raises(TargetServerTriggerConfigurationError) as exc:
            make_target_server_result_trigger(mock_client, mock_js, 2, _simulate_profile(result="simulate_methods"))
        message = str(exc.value)
        assert "triggers.result.mode" in message
        assert "SimulateResults" in message

    def test_missing_helper_folder_never_degrades_to_external(self, mock_client, mock_js):
        with pytest.raises(TargetServerTriggerConfigurationError):
            make_target_server_result_trigger(mock_client, mock_js, 2, _simulate_profile(result="simulate_methods"))

    async def test_builder_locates_the_folder_like_the_simulator_fixture(self, mock_client, mock_js, monkeypatch):
        import helpers.target_server_triggers as tst

        folder = MagicMock()
        seen: list[tuple] = []

        async def fake_find(js, ns_app, child):
            seen.append((js, ns_app, child))
            return folder

        monkeypatch.setattr(tst, "find_simulation_child", fake_find)
        trigger = await tst.build_target_server_result_trigger(
            mock_client, mock_js, 2, _simulate_profile(result="simulate_methods")
        )
        assert isinstance(trigger, SimulatorResultTrigger)
        assert seen == [(mock_js, 2, BN.SIMULATE_RESULTS_FOLDER)]

    async def test_builder_skips_discovery_for_other_modes(self, mock_client, mock_js, monkeypatch):
        import helpers.target_server_triggers as tst

        async def fail_find(js, ns_app, child):  # pragma: no cover - must not run
            raise AssertionError("simulator discovery must not run for non-simulate modes")

        monkeypatch.setattr(tst, "find_simulation_child", fail_find)
        trigger = await tst.build_target_server_result_trigger(mock_client, mock_js, None, build_default_profile())
        assert isinstance(trigger, ExternalResultTrigger)

    async def test_builder_reports_absent_helpers_as_configuration_error(self, mock_client, mock_js, monkeypatch):
        import helpers.target_server_triggers as tst

        async def no_folder(js, ns_app, child):
            return None

        monkeypatch.setattr(tst, "find_simulation_child", no_folder)
        with pytest.raises(TargetServerTriggerConfigurationError):
            await tst.build_target_server_result_trigger(
                mock_client, mock_js, None, _simulate_profile(result="simulate_methods")
            )


class TestSimulateMethodsEventTrigger:
    def test_simulate_methods_returns_the_existing_simulator_event_trigger(self):
        trigger = make_target_server_event_trigger(
            _simulate_profile(event="simulate_methods", condition="simulate_methods"),
            client=MagicMock(),
            ns_app=2,
            simulate_events_folder=MagicMock(),
        )
        assert isinstance(trigger, SimulatorEventTrigger)

    def test_missing_helper_folder_is_a_configuration_error(self):
        with pytest.raises(TargetServerTriggerConfigurationError) as exc:
            make_target_server_event_trigger(
                _simulate_profile(event="simulate_methods", condition="simulate_methods"), client=MagicMock()
            )
        assert "SimulateEventsAndConditions" in str(exc.value)

    def test_simulated_conditions_can_accompany_observed_events(self):
        trigger = make_target_server_event_trigger(
            _simulate_profile(event="observe_only", condition="simulate_methods"),
            client=MagicMock(),
            ns_app=2,
            simulate_events_folder=MagicMock(),
        )
        assert isinstance(trigger, SplitEventTrigger)
        assert isinstance(trigger._events, ExternalEventTrigger)
        assert isinstance(trigger._conditions, SimulatorEventTrigger)

    def test_condition_mode_error_names_the_condition_field(self):
        with pytest.raises(TargetServerTriggerConfigurationError, match="triggers.condition.mode"):
            make_target_server_event_trigger(
                _simulate_profile(event="observe_only", condition="simulate_methods"), client=MagicMock()
            )

    async def test_split_trigger_routes_each_call_to_its_adapter(self):
        events = MagicMock()
        events.is_simulator = False
        events.active_event_timeout_s = 7.0
        events.passive_observation_timeout_s = 3.0
        events.trigger_event = AsyncMock(return_value=TriggerOutcome(triggered=True, method="events"))
        events.trigger_bulk_events = AsyncMock(return_value=TriggerOutcome(triggered=True, method="bulk"))
        conditions = MagicMock()
        conditions.trigger_condition = AsyncMock(return_value=TriggerOutcome(triggered=True, method="condition"))

        split = SplitEventTrigger(events, conditions)
        assert split.is_simulator is False
        assert split.active_event_timeout_s == 7.0
        assert split.passive_observation_timeout_s == 3.0
        assert (await split.trigger_event(1, 2)).method == "events"
        assert (await split.trigger_bulk_events(1, 2, 3, 4)).method == "bulk"
        assert (await split.trigger_condition(1)).method == "condition"
        events.trigger_event.assert_awaited_once_with(1, 2)
        conditions.trigger_condition.assert_awaited_once_with(1)

    async def test_builder_locates_the_events_folder(self, monkeypatch):
        import helpers.target_server_triggers as tst

        folder = MagicMock()
        seen: list[tuple] = []

        async def fake_find(js, ns_app, child):
            seen.append((ns_app, child))
            return folder

        monkeypatch.setattr(tst, "find_simulation_child", fake_find)
        trigger = await tst.build_target_server_event_trigger(
            MagicMock(),
            MagicMock(),
            2,
            _simulate_profile(event="simulate_methods", condition="simulate_methods"),
        )
        assert isinstance(trigger, SimulatorEventTrigger)
        assert seen == [(2, BN.SIMULATE_EVENTS_AND_CONDITIONS)]

    async def test_builder_skips_discovery_for_other_modes(self, monkeypatch):
        import helpers.target_server_triggers as tst

        async def fail_find(js, ns_app, child):  # pragma: no cover - must not run
            raise AssertionError("simulator discovery must not run for non-simulate modes")

        monkeypatch.setattr(tst, "find_simulation_child", fail_find)
        trigger = await tst.build_target_server_event_trigger(MagicMock(), MagicMock(), None, build_default_profile())
        assert isinstance(trigger, ExternalEventTrigger)

    async def test_builder_reports_absent_helpers_as_configuration_error(self, monkeypatch):
        import helpers.target_server_triggers as tst

        async def no_folder(js, ns_app, child):
            return None

        monkeypatch.setattr(tst, "find_simulation_child", no_folder)
        with pytest.raises(TargetServerTriggerConfigurationError):
            await tst.build_target_server_event_trigger(
                MagicMock(), MagicMock(), 2, _simulate_profile(event="simulate_methods")
            )


class TestSimulatorManifestUsesSimulateMethods:
    """The checked-in simulator manifest must drive the real simulator triggers."""

    def test_simulator_manifest_declares_simulate_methods(self):
        from helpers.sut_manifest import build_preset

        profile = build_preset("simulator").to_execution_profile()
        assert profile.triggers.result.mode == "simulate_methods"
        assert profile.triggers.event.mode == "simulate_methods"
        assert profile.triggers.condition.mode == "simulate_methods"

    def test_simulator_manifest_yields_simulator_triggers(self):
        from helpers.sut_manifest import build_preset

        profile = build_preset("simulator").to_execution_profile()
        result = make_target_server_result_trigger(
            MagicMock(), MagicMock(), 2, profile, simulate_results_folder=MagicMock()
        )
        events = make_target_server_event_trigger(
            profile, client=MagicMock(), ns_app=2, simulate_events_folder=MagicMock()
        )
        assert isinstance(result, SimulatorResultTrigger)
        assert isinstance(events, SimulatorEventTrigger)


# ---------------------------------------------------------------------------
# Extended branch coverage for Target Server triggers
# ---------------------------------------------------------------------------


class TestTargetServerTriggersExtendedBranches:
    @pytest.fixture
    def base_profile(self):
        return build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://localhost:40451"},
                "triggers": {"result": {"mode": "start_selected_joining"}},
                "workflow_execution": {"allow_discovered_processes": True},
                "cu_execution": {
                    "state_changing_methods": {
                        "default_policy": "allow_all",
                    }
                },
            }
        )

    @pytest.mark.asyncio
    async def test_enable_tool_asset_management_none(self, base_profile):
        mock_client = MagicMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)
        trigger = StartSelectedJoiningResultTrigger(mock_client, MagicMock(), 2, base_profile)
        with patch("helpers.node_discovery.find_child_by_browse_name", AsyncMock(return_value=None)):
            res = await trigger._enable_tool("urn:tool:1")
            assert res is False

    @pytest.mark.asyncio
    async def test_enable_tool_method_set_none(self, base_profile):
        mock_client = MagicMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)
        trigger = StartSelectedJoiningResultTrigger(mock_client, MagicMock(), 2, base_profile)
        with patch("helpers.node_discovery.find_child_by_browse_name", AsyncMock(return_value=MagicMock())):
            with patch("helpers.node_discovery.find_method_set", AsyncMock(return_value=None)):
                res = await trigger._enable_tool("urn:tool:1")
                assert res is False

    @pytest.mark.asyncio
    async def test_ensure_tool_enabled_always_policy(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "extension_fields": {"enable_asset_policy": "always"},
                    "state_changing_methods": {"default_policy": "allow_all"},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        trigger._enable_tool = AsyncMock(return_value=True)
        trigger._read_tool_enabled = AsyncMock(return_value=True)
        res = await trigger._ensure_tool_enabled("urn:tool:1")
        assert res is True
        trigger._enable_tool.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_resolve_tool_piu_discovery_exception(self, base_profile):
        mock_client = MagicMock()
        mock_client.get_namespace_index = AsyncMock(side_effect=RuntimeError("Discovery error"))
        trigger = StartSelectedJoiningResultTrigger(mock_client, MagicMock(), 2, base_profile)
        piu = await trigger._resolve_tool_piu()
        assert piu == ""

    @pytest.mark.asyncio
    async def test_get_joining_process_list_failure_and_scalar(self, base_profile):
        from helpers.method_caller import MethodCallResult

        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, base_profile)
        trigger._resolve_ijt_namespace_index = AsyncMock(return_value=2)

        with patch(
            "helpers.method_caller.find_and_call_method",
            AsyncMock(return_value=MethodCallResult(success=False, error=Exception("Fail"))),
        ):
            res = await trigger._get_joining_process_list(MagicMock(), "urn:tool:1")
            assert res == []

        with patch(
            "helpers.method_caller.find_and_call_method",
            AsyncMock(return_value=MethodCallResult(success=True, output="single_process_obj")),
        ):
            res2 = await trigger._get_joining_process_list(MagicMock(), "urn:tool:1")
            assert res2 == ["single_process_obj"]

        with patch(
            "helpers.method_caller.find_and_call_method",
            AsyncMock(return_value=MethodCallResult(success=True, output=[("p1", "p2")])),
        ):
            res3 = await trigger._get_joining_process_list(MagicMock(), "urn:tool:1")
            assert res3 == ["p1", "p2"]

    def test_make_process_identification_ua_attribute_error(self, base_profile):
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, base_profile)
        with patch("asyncua.ua", spec=[]):
            res = trigger._make_process_identification(MagicMock())
            assert res is None

    @pytest.mark.asyncio
    async def test_trigger_intervention_unsupported_method(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "extension_fields": {"intervention_method": "NonExistentMethod"},
                    "state_changing_methods": {"default_policy": "allow_all"},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        outcome = await trigger._trigger_intervention()
        assert outcome.triggered is False
        assert "Unsupported intervention_method" in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_trigger_intervention_disallowed_method(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "extension_fields": {"intervention_method": "IncrementJoiningProcessCounter"},
                    "state_changing_methods": {"default_policy": "require_explicit_opt_in", "allowed_methods": []},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        outcome = await trigger._trigger_intervention()
        assert outcome.triggered is False
        assert "not allowed" in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_trigger_intervention_abort_joining_process(self, base_profile):
        from helpers.method_caller import MethodCallResult

        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["remote_abort_job"]},
                "selection": {"joining_process": {"policy": "exact_match", "joining_process_id": "P1"}},
                "cu_execution": {
                    "extension_fields": {
                        "intervention_method": "AbortJoiningProcess",
                        "allow_destructive_methods": True,
                        "intervention_message": "Intervention text",
                    },
                    "state_changing_methods": {"default_policy": "allow_all"},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(), MagicMock(), 2, profile, subscription_client=MagicMock()
        )
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._get_joining_process_list = AsyncMock(return_value=[MagicMock(JoiningProcessId="P1")])
        trigger._resolve_ijt_namespace_index = AsyncMock(return_value=2)

        trigger._make_process_identification = MagicMock(
            return_value=SimpleNamespace(JoiningProcessId="P1", JoiningProcessOriginId="", SelectionName="")
        )
        with (
            patch(
                "helpers.method_caller.find_and_call_method",
                AsyncMock(return_value=MethodCallResult(success=True, output=0)),
            ),
            patch("helpers.result_collector.ResultCollector", return_value=_intervention_collector("P1")),
        ):
            outcome = await trigger._trigger_intervention()
            assert outcome.triggered is True

    @pytest.mark.asyncio
    async def test_trigger_intervention_increment_count(self, base_profile):
        from helpers.method_caller import MethodCallResult

        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "selection": {"joining_process": {"policy": "exact_match", "joining_process_id": "P1"}},
                "cu_execution": {
                    "extension_fields": {
                        "intervention_method": "IncrementJoiningProcessCounter",
                        "intervention_count": 3,
                    },
                    "state_changing_methods": {"default_policy": "allow_all"},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(), MagicMock(), 2, profile, subscription_client=MagicMock()
        )
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._get_joining_process_list = AsyncMock(return_value=[MagicMock(JoiningProcessId="P1")])
        trigger._resolve_ijt_namespace_index = AsyncMock(return_value=2)

        trigger._make_process_identification = MagicMock(
            return_value=SimpleNamespace(JoiningProcessId="P1", JoiningProcessOriginId="", SelectionName="")
        )
        with (
            patch(
                "helpers.method_caller.find_and_call_method",
                AsyncMock(return_value=MethodCallResult(success=True, output=0)),
            ),
            patch("helpers.result_collector.ResultCollector", return_value=_intervention_collector("P1")),
        ):
            outcome = await trigger._trigger_intervention()
            assert outcome.triggered is True

    @pytest.mark.asyncio
    async def test_trigger_intervention_jpm_none_or_process_none(self, base_profile):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "extension_fields": {"intervention_method": "IncrementJoiningProcessCounter"},
                    "state_changing_methods": {"default_policy": "allow_all"},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        trigger._get_joining_process_management = AsyncMock(return_value=None)
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        o1 = await trigger._trigger_intervention()
        assert o1.triggered is False

        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._get_joining_process_list = AsyncMock(return_value=[])
        o2 = await trigger._trigger_intervention()
        assert o2.triggered is False

    @pytest.mark.asyncio
    async def test_read_tool_enabled_calls_discovery(self, base_profile):
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, base_profile)
        trigger._client.get_namespace_index = AsyncMock(return_value=2)
        with patch("helpers.node_discovery.read_tool_enabled", AsyncMock(return_value=True)):
            res = await trigger._read_tool_enabled("urn:tool:1")
            assert res is True

    @pytest.mark.asyncio
    async def test_resolve_tool_piu_from_profile_directly(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {"tool": {"product_instance_uri": "urn:tool:explicit"}},
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        assert await trigger._resolve_tool_piu() == "urn:tool:explicit"

    @pytest.mark.asyncio
    async def test_run_workflow_enable_tool_fails(self, base_profile):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"allow_discovered_processes": True},
                "cu_execution": {
                    "state_changing_methods": {
                        "default_policy": "require_explicit_opt_in",
                        "allowed_methods": ["EnableAsset", "SelectJoiningProcess", "StartSelectedJoining"],
                    }
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._ensure_tool_enabled = AsyncMock(return_value=False)
        outcome = await trigger._run_workflow(1)
        assert outcome.triggered is False
        assert "EnableAsset failed" in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_run_workflow_no_matching_process(self, base_profile):
        mock_client = MagicMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)
        trigger = StartSelectedJoiningResultTrigger(mock_client, MagicMock(), 2, base_profile)
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._ensure_tool_enabled = AsyncMock(return_value=True)
        trigger._get_joining_process_list = AsyncMock(return_value=[MagicMock(JoiningProcessId="P1")])
        trigger._choose_joining_processes = MagicMock(return_value=[])
        outcome = await trigger._run_workflow(1)
        assert outcome.triggered is False
        assert "No joining process matched" in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_run_workflow_multi_operation_without_subscription_client(self, base_profile):
        mock_client = MagicMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)
        trigger = StartSelectedJoiningResultTrigger(mock_client, MagicMock(), 2, base_profile, subscription_client=None)
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._ensure_tool_enabled = AsyncMock(return_value=True)
        trigger._get_joining_process_list = AsyncMock(
            return_value=[MagicMock(JoiningProcessId="P1", JoiningProcessMetaData=SimpleNamespace(Classification=4))]
        )
        trigger._select_joining_process = AsyncMock(return_value=True)
        outcome = await trigger._run_workflow(2)
        assert outcome.triggered is False
        assert "requires a separate subscription client" in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_run_workflow_start_selected_joining_fails(self, base_profile):
        mock_client = MagicMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)
        trigger = StartSelectedJoiningResultTrigger(
            mock_client, MagicMock(), 2, base_profile, subscription_client=MagicMock()
        )
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._ensure_tool_enabled = AsyncMock(return_value=True)
        trigger._get_joining_process_list = AsyncMock(
            return_value=[MagicMock(JoiningProcessId="P1", JoiningProcessMetaData=SimpleNamespace(Classification=4))]
        )
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._start_selected_joining = AsyncMock(return_value=False)
        collector = MagicMock()
        collector.__aenter__ = AsyncMock(return_value=collector)
        collector.__aexit__ = AsyncMock(return_value=None)
        collector.discard_pending = MagicMock()
        with patch("helpers.result_collector.ResultCollector", return_value=collector):
            outcome = await trigger._run_workflow(1)
        assert outcome.triggered is False
        assert "StartSelectedJoining failed" in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_select_joining_process_none_identification(self, base_profile):
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, base_profile)
        trigger._make_process_identification = MagicMock(return_value=None)
        assert await trigger._select_joining_process(MagicMock(), MagicMock(), "urn:tool:1") is False

    @pytest.mark.asyncio
    async def test_trigger_intervention_identification_none_and_method_fail(self, base_profile):
        from helpers.method_caller import MethodCallResult

        profile = build_execution_profile(
            {
                "schema_version": 1,
                "workflow_execution": {"approved_workflows": ["counter_intervention"]},
                "selection": {"joining_process": {"policy": "exact_match", "joining_process_id": "P1"}},
                "cu_execution": {
                    "extension_fields": {"intervention_method": "IncrementJoiningProcessCounter"},
                    "state_changing_methods": {"default_policy": "allow_all"},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(), MagicMock(), 2, profile, subscription_client=MagicMock()
        )
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._get_joining_process_list = AsyncMock(return_value=[MagicMock(JoiningProcessId="P1")])
        trigger._make_process_identification = MagicMock(return_value=None)
        o1 = await trigger._trigger_intervention()
        assert o1.triggered is False
        assert "unavailable" in (o1.skip_reason or "")

        trigger._make_process_identification = MagicMock(return_value=MagicMock(JoiningProcessId="P1"))
        trigger._resolve_ijt_namespace_index = AsyncMock(return_value=2)
        with (
            patch(
                "helpers.method_caller.find_and_call_method",
                AsyncMock(return_value=MethodCallResult(success=True, output=[1, "Domain Error"])),
            ),
            patch("helpers.result_collector.ResultCollector", return_value=_intervention_collector("P1")),
        ):
            o2 = await trigger._trigger_intervention()
            assert o2.triggered is False
            assert "Domain Error" in (o2.skip_reason or "")
            assert o2.reason_code == "mutation_outcome_unknown"

    def test_method_succeeded_exception_branch(self, base_profile):
        from helpers.method_caller import MethodCallResult

        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, base_profile)

        class FaultyStatusCode:
            def is_good(self):
                raise TypeError("status code error")

        with patch("asyncua.ua.StatusCode", FaultyStatusCode):
            res = trigger._method_succeeded("Method", MethodCallResult(success=True, output=[FaultyStatusCode()]))
            assert res is True

    def test_process_field_and_selection_branches(self):
        # Empty field resolution
        res = StartSelectedJoiningResultTrigger._process_field(MagicMock(spec=[]), "field1", "field2")
        assert res == ""

        # Exact match with selection name match (line 383)
        p_name = MagicMock(AssociatedEntities=[MagicMock(Name="SelectionName", EntityId="MatchName")])
        profile_name = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "match_by": "selection_name",
                        "selection_name": "MatchName",
                    }
                },
            }
        )
        t_name = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile_name)
        assert t_name._choose_joining_process([p_name]) is p_name

        # Exact match with configured IDs that match nothing (line 385)
        profile_no_match = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {"joining_process": {"policy": "exact_match", "joining_process_id": "NonExistent"}},
            }
        )
        t_no_match = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile_no_match)
        assert t_no_match._choose_joining_process([MagicMock(JoiningProcessId="Other")]) is None

    @pytest.mark.asyncio
    async def test_run_workflow_multi_operation_collector_times_out(self, base_profile):
        mock_client = MagicMock()
        mock_client.get_namespace_index = AsyncMock(return_value=2)
        mock_sub_client = MagicMock()
        mock_sub_client.get_namespace_index = AsyncMock(return_value=2)
        trigger = StartSelectedJoiningResultTrigger(
            mock_client,
            MagicMock(),
            2,
            base_profile,
            subscription_client=mock_sub_client,
        )
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._ensure_tool_enabled = AsyncMock(return_value=True)
        trigger._get_joining_process_list = AsyncMock(
            return_value=[MagicMock(JoiningProcessId="P1", JoiningProcessMetaData=SimpleNamespace(Classification=4))]
        )
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._start_selected_joining = AsyncMock(return_value=True)

        mock_collector = MagicMock()
        mock_collector.__aenter__ = AsyncMock(return_value=mock_collector)
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=False, timed_out=True)
        )
        mock_collector.discard_pending = MagicMock()
        mock_collector.collect_pending_terminal = MagicMock(return_value=None)

        with patch("helpers.result_collector.ResultCollector", return_value=mock_collector):
            outcome = await trigger._run_workflow(2)
            assert outcome.triggered is False
            assert "No correlated result" in (outcome.skip_reason or "")

    @pytest.mark.asyncio
    async def test_trigger_operations_timeout_and_exception(self, base_profile):
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, base_profile)

        async def _timeout_workflow(*_a, **_kw):
            raise asyncio.TimeoutError()

        trigger._run_workflow = _timeout_workflow
        outcome = await trigger._trigger_operations(1)
        assert outcome.triggered is False
        assert "timed out" in (outcome.skip_reason or "")

        async def _error_workflow(*_a, **_kw):
            raise RuntimeError("Workflow failed unexpectedly")

        trigger._run_workflow = _error_workflow
        outcome2 = await trigger._trigger_operations(1)
        assert outcome2.triggered is False
        assert "Workflow failed" in (outcome2.skip_reason or "")

    @pytest.mark.asyncio
    async def test_trigger_batch_or_sync_intervention_and_job_policies(self, base_profile):
        from helpers.namespaces import ResultClassification

        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, base_profile)
        trigger._trigger_intervention = AsyncMock(return_value=TargetServerTriggerOutcome(triggered=True))
        trigger.trigger_single = AsyncMock(return_value=TargetServerTriggerOutcome(triggered=True))
        trigger._trigger_operations = AsyncMock(return_value=TargetServerTriggerOutcome(triggered=True))

        res = await trigger.trigger_batch_or_sync(ResultClassification.INTERVENTION_RESULT)
        assert res.triggered is True
        trigger._trigger_intervention.assert_awaited_once()

        res3 = await trigger.trigger_job()
        assert res3.triggered is True

    def test_normalize_classification_and_get_selection(self):
        from helpers.namespaces import ResultClassification

        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "Default_PSet",
                    },
                    "joining_processes": {
                        "job": {
                            "policy": "exact_match",
                            "joining_process_id": "Job_Process_1",
                        },
                        "batch": {
                            "policy": "exact_match",
                            "joining_process_id": "Batch_Process_1",
                        },
                    },
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)

        assert trigger._normalize_classification(None) == ""
        assert trigger._normalize_classification(ResultClassification.SINGLE_RESULT) == "single"
        assert trigger._normalize_classification(ResultClassification.JOB_RESULT) == "job"
        assert trigger._normalize_classification(ResultClassification.BATCH_RESULT) == "batch"
        assert trigger._normalize_classification(ResultClassification.SYNC_RESULT) == "sync"
        assert trigger._normalize_classification(ResultClassification.STITCHING_RESULT) == "stitching"
        assert trigger._normalize_classification(ResultClassification.INTERVENTION_RESULT) == "intervention"
        assert trigger._normalize_classification(999) == ""
        assert trigger._normalize_classification("  JOB ") == "job"

        sel_job, key_job = trigger._get_selection_for_classification("job")
        assert key_job == "job"
        assert sel_job.joining_process_id == "Job_Process_1"

        sel_batch, key_batch = trigger._get_selection_for_classification(ResultClassification.BATCH_RESULT)
        assert key_batch == "batch"
        assert sel_batch.joining_process_id == "Batch_Process_1"

        sel_default, key_default = trigger._get_selection_for_classification("single")
        assert key_default == "single"
        assert sel_default.joining_process_id == "Default_PSet"

    @pytest.mark.asyncio
    async def test_choose_joining_process_with_classification(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "Prog_1",
                    },
                    "joining_processes": {
                        "job": {
                            "policy": "exact_match",
                            "joining_process_id": "Job_1",
                        },
                    },
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)

        proc_prog = MagicMock()
        proc_prog.JoiningProcessId = "Prog_1"
        proc_prog.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM
        proc_job = MagicMock()
        proc_job.JoiningProcessId = "Job_1"
        proc_job.JoiningProcessMetaData.Classification = JoiningProcessClassification.JOB
        processes = [proc_prog, proc_job]

        chosen_single = trigger._choose_joining_process(processes, classification="single")
        assert chosen_single == proc_prog

        chosen_job = trigger._choose_joining_process(processes, classification="job")
        assert chosen_job == proc_job

        chosen_unknown = trigger._choose_joining_process(processes, classification="sync")
        assert chosen_unknown is None

    def test_result_specific_exact_match_allows_candidate_with_different_process_classification(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_processes": {
                        "job": {
                            "policy": "exact_match",
                            "joining_process_id": "ConfiguredJob",
                        }
                    }
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        wrong_class = MagicMock(JoiningProcessId="ConfiguredJob")
        wrong_class.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM
        unreadable_class = MagicMock(JoiningProcessId="ConfiguredJob")
        unreadable_class.JoiningProcessMetaData.Classification = None

        assert trigger._choose_joining_process([wrong_class], classification="job") is wrong_class
        assert trigger._choose_joining_process([unreadable_class], classification="job") is unreadable_class

    def test_default_exact_selector_does_not_cross_classifications(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "ConfiguredProgram",
                    }
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        program = MagicMock(JoiningProcessId="ConfiguredProgram")
        program.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM

        assert trigger._choose_joining_process([program], classification="batch") is None

    def test_first_compatible_batch_falls_back_to_job_candidate(self):
        profile = build_execution_profile({"schema_version": 1})
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        program = MagicMock(JoiningProcessId="Program")
        program.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM
        job = MagicMock(JoiningProcessId="Job")
        job.JoiningProcessMetaData.Classification = JoiningProcessClassification.JOB

        assert trigger._choose_joining_process([program, job], classification="batch") is job

    def test_first_compatible_single_uses_programs_in_server_returned_order(self):
        profile = build_execution_profile({"schema_version": 1})
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        job = MagicMock(JoiningProcessId="Job")
        job.JoiningProcessMetaData.Classification = JoiningProcessClassification.JOB
        first = MagicMock(JoiningProcessId="Current-Program-2")
        first.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM
        second = MagicMock(JoiningProcessId="Current-Program-1")
        second.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM

        assert trigger._choose_joining_processes([job, first, second], classification="single") == [first, second]
        assert trigger._choose_joining_process([job, first, second], classification="single") is first

    def test_first_compatible_prefers_direct_batch_over_job(self):
        profile = build_execution_profile({"schema_version": 1})
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        job = MagicMock(JoiningProcessId="Job")
        job.JoiningProcessMetaData.Classification = JoiningProcessClassification.JOB
        batch = MagicMock(JoiningProcessId="Batch")
        batch.JoiningProcessMetaData.Classification = JoiningProcessClassification.BATCH

        assert trigger._choose_joining_process([job, batch], classification="batch") is batch

    def test_all_compatible_returns_direct_and_compound_candidates(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_processes": {
                        "batch": {
                            "policy": "all_compatible",
                        }
                    }
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        program = MagicMock(JoiningProcessId="Program")
        program.JoiningProcessMetaData.Classification = JoiningProcessClassification.PROGRAM
        job = MagicMock(JoiningProcessId="Job")
        job.JoiningProcessMetaData.Classification = JoiningProcessClassification.JOB
        batch = MagicMock(JoiningProcessId="Batch")
        batch.JoiningProcessMetaData.Classification = JoiningProcessClassification.BATCH

        assert trigger._choose_joining_processes([program, job, batch], classification="batch") == [
            batch,
            job,
        ]

    @pytest.mark.asyncio
    async def test_get_selection_for_intervention_with_counter_parent_process(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "extension_fields": {
                        "counter_parent_process": {
                            "joining_process_id": "PARENT-1",
                            "joining_process_origin_id": "PARENT-ORIGIN-1",
                            "selection_name": "ParentName",
                        }
                    }
                },
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "Prog_1",
                    }
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        sel, key = trigger._get_selection_for_classification("intervention")
        assert key == "intervention"
        assert sel.joining_process_id == "PARENT-1"
        assert sel.joining_process_origin_id == "PARENT-ORIGIN-1"
        assert sel.selection_name == "ParentName"

    @pytest.mark.asyncio
    async def test_get_selection_for_intervention_accepts_selection_name_only_parent(self):
        """selection_name alone is a usable selector (matching _selection_has_selector),
        so a counter_parent_process configured with only a name must be honoured."""
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "extension_fields": {
                        "counter_parent_process": {
                            "match_by": "selection_name",
                            "selection_name": "ParentOnlyName",
                        }
                    }
                },
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "Prog_1",
                    }
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        sel, key = trigger._get_selection_for_classification("intervention")
        assert key == "intervention"
        assert sel is not profile.selection.joining_process
        assert sel.selection_name == "ParentOnlyName"
        assert sel.joining_process_id == ""
        assert trigger._selection_has_selector(sel) is True

        # ...and it must actually select the advertised parent process.
        entity = MagicMock()
        entity.Name = "SelectionName"
        entity.EntityId = "ParentOnlyName"
        parent = MagicMock()
        parent.JoiningProcessId = "SOME-OTHER-ID"
        parent.AssociatedEntities = [entity]
        other = MagicMock()
        other.JoiningProcessId = "Prog_1"
        other.AssociatedEntities = []
        assert trigger._choose_joining_process([other, parent], classification="intervention") is parent

    @pytest.mark.asyncio
    async def test_get_selection_for_intervention_ignores_selectorless_counter_parent_process(self):
        """A counter_parent_process with no selector at all must still fall back to
        the default selection instead of producing an unmatchable exact_match."""
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "extension_fields": {"counter_parent_process": {"joining_process_id": "", "selection_name": ""}}
                },
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "Prog_1",
                    }
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        sel, key = trigger._get_selection_for_classification("intervention")
        assert key == "intervention"
        assert sel is profile.selection.joining_process

    @pytest.mark.asyncio
    async def test_get_selection_for_intervention_falls_back_to_default_joining_process(self):
        """Regression: an unconfigured intervention selection must fall back to the
        documented default selection.joining_process entry, never to an empty
        exact_match selector that can never match any advertised process."""
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "Prog_1",
                    },
                    "joining_processes": {
                        "job": {
                            "policy": "exact_match",
                            "joining_process_id": "Job_1",
                        }
                    },
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        sel, key = trigger._get_selection_for_classification("intervention")
        assert key == "intervention"
        assert sel is profile.selection.joining_process
        assert sel.policy == "exact_match"
        assert sel.joining_process_id == "Prog_1"

        # The fallback must actually select a process rather than matching nothing.
        proc = MagicMock()
        proc.JoiningProcessId = "Prog_1"
        proc.AssociatedEntities = []
        assert trigger._choose_joining_process([proc], classification="intervention") is proc

    @pytest.mark.asyncio
    async def test_get_selection_for_intervention_prefers_explicit_intervention_entry(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {
                    "joining_process": {
                        "policy": "exact_match",
                        "joining_process_id": "Prog_1",
                    },
                    "joining_processes": {
                        "intervention": {
                            "policy": "exact_match",
                            "joining_process_id": "Intervention_1",
                        }
                    },
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        sel, key = trigger._get_selection_for_classification("intervention")
        assert key == "intervention"
        assert sel.joining_process_id == "Intervention_1"

    def test_empty_exact_match_selection_is_reported_as_configuration_error(self):
        """An exact_match selection with no selectors can never match — it must be
        reported, not silently resolved to the first advertised process."""
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "selection": {"joining_process": {"policy": "exact_match"}},
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        proc = MagicMock()
        proc.JoiningProcessId = "Prog_1"
        proc.AssociatedEntities = []
        assert trigger._choose_joining_process([proc]) is None
        assert trigger._selection_has_selector(profile.selection.joining_process) is False

    @pytest.mark.asyncio
    async def test_run_workflow_reports_empty_exact_match_as_configuration_error(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {"allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"]}
                },
                "selection": {
                    "tool": {"policy": "exact_match", "product_instance_uri": "Tool_1"},
                    "joining_process": {"policy": "exact_match"},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile, ns_ijt=2)
        proc = MagicMock()
        proc.JoiningProcessId = "Prog_1"
        proc.AssociatedEntities = []
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._get_joining_process_list = AsyncMock(return_value=[proc])

        outcome = await trigger._run_workflow(1, classification="single")
        assert outcome.triggered is False
        assert "configuration error" in (outcome.skip_reason or "").lower()

    @pytest.mark.asyncio
    async def test_run_workflow_multi_operation_breaks_early_on_terminal_job_result(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://localhost:40451"},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining", "EnableAsset"]
                    }
                },
                "selection": {
                    "tool": {"policy": "exact_match", "product_instance_uri": "Tool_1"},
                    "joining_processes": {
                        "job": {"policy": "exact_match", "joining_process_id": "Job_1"},
                    },
                },
                "workflow_execution": {
                    "max_start_invocations": 6,
                    "expected_results": {"timeout_seconds": 5},
                },
            }
        )
        mock_client = MagicMock()
        mock_sub_client = MagicMock()
        mock_js = MagicMock()
        trigger = StartSelectedJoiningResultTrigger(
            mock_client, mock_js, 2, profile, ns_ijt=2, subscription_client=mock_sub_client
        )

        mock_jpm = MagicMock()
        proc = MagicMock()
        proc.JoiningProcessId = "Job_1"
        proc.JoiningProcessOriginId = "Job_Orig_1"
        proc.JoiningProcessMetaData.Classification = JoiningProcessClassification.JOB
        proc.AssociatedEntities = []

        trigger._get_joining_process_management = AsyncMock(return_value=mock_jpm)
        trigger._get_joining_process_list = AsyncMock(return_value=[proc])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._ensure_tool_enabled = AsyncMock(return_value=True)
        trigger._start_selected_joining = AsyncMock(return_value=True)

        meta = MagicMock()
        meta.Classification = ResultClassification.JOB_RESULT
        meta.AssociatedEntities = [
            MagicMock(EntityId="Tool_1"),
            MagicMock(EntityId="Job_1"),
        ]
        job_result = MagicMock(ResultMetaData=meta)

        mock_collector = MagicMock()
        mock_collector.__aenter__ = AsyncMock(return_value=mock_collector)
        mock_collector.__aexit__ = AsyncMock(return_value=None)
        mock_collector.discard_pending = MagicMock(return_value=None)
        mock_collector.collect_pending_terminal = MagicMock(return_value=None)
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=True, terminal_result=job_result)
        )
        progression = ResultProgression(
            classification=ResultClassification.JOB_RESULT,
            final_result=job_result,
            all_results=(job_result,),
        )
        mock_collector.collect_progression = AsyncMock(return_value=progression)

        with patch("helpers.result_collector.ResultCollector", return_value=mock_collector):
            outcome = await trigger._run_workflow(6, classification="job")

        assert outcome.triggered is True
        assert outcome.method == "StartSelectedJoining"
        # The terminal JobResult arrives on the first operation, so the workflow
        # must stop immediately instead of issuing the remaining five starts.
        assert trigger._start_selected_joining.await_count == 1
        assert mock_collector.collect_correlated_operation_outcome.await_count == 1
        assert mock_collector.discard_pending.call_count == 1
        assert outcome.operation_count == 1
        assert outcome.result_progression is progression

    @pytest.mark.asyncio
    async def test_run_workflow_rejects_candidate_without_terminal_result_evidence(self):
        """Operation results cannot prove that a candidate emits the requested JobResult."""
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "target": {"endpoint": "opc.tcp://localhost:40451"},
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining", "EnableAsset"]
                    }
                },
                "selection": {
                    "tool": {"policy": "exact_match", "product_instance_uri": "Tool_1"},
                    "joining_processes": {
                        "job": {"policy": "exact_match", "joining_process_id": "Job_1"},
                    },
                },
                "workflow_execution": {
                    "max_start_invocations": 3,
                    "expected_results": {"timeout_seconds": 5},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(), MagicMock(), 2, profile, ns_ijt=2, subscription_client=MagicMock()
        )
        proc = MagicMock()
        proc.JoiningProcessId = "Job_1"
        proc.JoiningProcessOriginId = "Job_Orig_1"
        proc.JoiningProcessMetaData.Classification = JoiningProcessClassification.JOB
        proc.AssociatedEntities = []
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._get_joining_process_list = AsyncMock(return_value=[proc])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._ensure_tool_enabled = AsyncMock(return_value=True)
        trigger._start_selected_joining = AsyncMock(return_value=True)

        mock_collector = MagicMock()
        mock_collector.__aenter__ = AsyncMock(return_value=mock_collector)
        mock_collector.__aexit__ = AsyncMock(return_value=None)
        mock_collector.discard_pending = MagicMock(return_value=None)
        mock_collector.collect_pending_terminal = MagicMock(return_value=None)
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=True, terminal_result=None)
        )
        mock_collector.collect_progression = AsyncMock(
            return_value=ResultProgression(classification=ResultClassification.JOB_RESULT, timed_out=True)
        )

        with patch("helpers.result_collector.ResultCollector", return_value=mock_collector):
            outcome = await trigger._run_workflow(20, classification="job")

        assert outcome.triggered is False
        assert "metadata alone does not prove result capability" in (outcome.skip_reason or "")
        assert trigger._start_selected_joining.await_count == 3
        assert mock_collector.collect_correlated_operation_outcome.await_count == 3
        assert outcome.operation_count == 3

    @pytest.mark.asyncio
    async def test_batch_workflow_preserves_classification_and_overall_safety_ceilings(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {"allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"]}
                },
                "selection": {
                    "tool": {"policy": "exact_match", "product_instance_uri": "Tool_1"},
                    "joining_processes": {
                        "batch": {"policy": "exact_match", "joining_process_id": "Batch_1"},
                    },
                },
                "workflow_execution": {
                    "max_start_invocations": 6,
                    "expected_results": {"timeout_seconds": 5},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(), MagicMock(), 2, profile, ns_ijt=2, subscription_client=MagicMock()
        )
        process = MagicMock()
        process.JoiningProcessId = "Batch_1"
        process.JoiningProcessOriginId = "Batch_Origin_1"
        process.JoiningProcessMetaData.Classification = JoiningProcessClassification.BATCH
        process.AssociatedEntities = []
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._start_selected_joining = AsyncMock(return_value=True)

        collector = MagicMock()
        collector.__aenter__ = AsyncMock(return_value=collector)
        collector.__aexit__ = AsyncMock(return_value=None)
        collector.discard_pending = MagicMock(return_value=None)
        collector.collect_pending_terminal = MagicMock(return_value=None)
        collector.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=True, terminal_result=None)
        )
        collector.collect_progression = AsyncMock(
            return_value=ResultProgression(classification=ResultClassification.BATCH_RESULT, timed_out=True)
        )

        with patch("helpers.result_collector.ResultCollector", return_value=collector):
            outcome = await trigger._run_workflow(20, classification="batch")

        assert outcome.triggered is False
        assert trigger._start_selected_joining.await_count == 3
        assert outcome.starts_issued == 3

    @pytest.mark.asyncio
    async def test_cross_classification_candidate_requires_subscription_evidence(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"],
                    }
                },
                "selection": {
                    "tool": {"policy": "exact_match", "product_instance_uri": "Tool_1"},
                    "joining_processes": {
                        "batch": {
                            "policy": "exact_match",
                            "joining_process_id": "ImplicitBatchJob",
                        }
                    },
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile, ns_ijt=2)
        process = MagicMock(JoiningProcessId="ImplicitBatchJob", JoiningProcessOriginId="")
        process.JoiningProcessMetaData.Classification = JoiningProcessClassification.JOB
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._start_selected_joining = AsyncMock(return_value=True)

        outcome = await trigger._run_workflow(1, classification="batch")

        assert outcome.triggered is False
        assert "subscription client" in (outcome.skip_reason or "")
        trigger._start_selected_joining.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("policy", "terminal_by_candidate", "proven_ids", "rejected_ids", "selected_id"),
        [
            ("first_compatible", (False, True), (), ("DirectBatch",), "DirectBatch"),
            ("all_compatible", (True, False), ("DirectBatch",), ("ImplicitBatchJob",), "DirectBatch"),
            ("all_compatible", (True, True), ("DirectBatch", "ImplicitBatchJob"), (), "DirectBatch"),
        ],
    )
    async def test_run_workflow_exercises_ordered_candidates_by_policy(
        self,
        policy,
        terminal_by_candidate,
        proven_ids,
        rejected_ids,
        selected_id,
    ):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"],
                    }
                },
                "selection": {
                    "tool": {"policy": "exact_match", "product_instance_uri": "Tool_1"},
                    "joining_processes": {"batch": {"policy": policy}},
                },
                "workflow_execution": {"max_start_invocations": 1, "allow_discovered_processes": True},
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(),
            MagicMock(),
            2,
            profile,
            ns_ijt=2,
            subscription_client=MagicMock(),
        )
        direct = SimpleNamespace(
            JoiningProcessId="DirectBatch",
            JoiningProcessOriginId="",
            JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.BATCH),
        )
        compound = SimpleNamespace(
            JoiningProcessId="ImplicitBatchJob",
            JoiningProcessOriginId="",
            JoiningProcessMetaData=SimpleNamespace(Classification=JoiningProcessClassification.JOB),
        )
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._get_joining_process_list = AsyncMock(return_value=[compound, direct])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._start_selected_joining = AsyncMock(return_value=True)

        collectors = []
        for process, has_terminal in zip((direct, compound), terminal_by_candidate, strict=True):
            terminal = SimpleNamespace(
                ResultMetaData=SimpleNamespace(
                    ResultId=f"{process.JoiningProcessId}-batch",
                    Classification=ResultClassification.BATCH_RESULT,
                    IsPartial=False,
                    ResultState=1,
                    AssociatedEntities=[
                        SimpleNamespace(EntityId="Tool_1"),
                        SimpleNamespace(EntityId=process.JoiningProcessId),
                    ],
                )
            )
            process_terminal = terminal
            if process is compound:
                process_terminal = SimpleNamespace(
                    ResultMetaData=SimpleNamespace(
                        ResultId="job-terminal",
                        Classification=ResultClassification.JOB_RESULT,
                        IsPartial=False,
                        ResultState=1,
                        AssociatedEntities=[
                            SimpleNamespace(EntityId="Tool_1"),
                            SimpleNamespace(EntityId=process.JoiningProcessId),
                        ],
                    ),
                    References=[SimpleNamespace(ResultId=terminal.ResultMetaData.ResultId)],
                )
            collector = MagicMock()
            collector.__aenter__ = AsyncMock(return_value=collector)
            collector.__aexit__ = AsyncMock(return_value=None)
            collector.discard_pending.return_value = 0
            collector.collect_pending_terminal.return_value = None
            collector.collect_correlated_operation_outcome = AsyncMock(
                return_value=CorrelatedOperationOutcome(
                    operation_confirmed=True,
                    terminal_result=process_terminal if has_terminal else None,
                )
            )
            collector.collect_progression = AsyncMock(
                return_value=ResultProgression(
                    classification=ResultClassification.JOB_RESULT
                    if process is compound
                    else ResultClassification.BATCH_RESULT,
                    final_result=process_terminal if has_terminal else None,
                    all_results=(terminal, process_terminal) if has_terminal else (),
                )
            )
            collectors.append(collector)

        from helpers.result_collector import ResultCollector

        with patch("helpers.result_collector.ResultCollector", side_effect=collectors) as factory:
            factory.progression_from_capture.side_effect = ResultCollector.progression_from_capture
            factory.related_capture.side_effect = ResultCollector.related_capture
            outcome = await trigger._run_workflow(1, classification="batch")

        assert outcome.triggered is (not rejected_ids)
        assert outcome.joining_process_id == selected_id
        attempted = 1 if policy == "first_compatible" else 2
        assert outcome.candidate_process_ids == ("DirectBatch", "ImplicitBatchJob")[:attempted]
        assert outcome.proven_process_ids == proven_ids
        assert outcome.rejected_process_ids == rejected_ids
        assert outcome.starts_issued == attempted
        assert outcome.results_confirmed == attempted
        assert trigger._select_joining_process.await_count == attempted
        assert trigger._start_selected_joining.await_count == attempted

    @pytest.mark.asyncio
    async def test_run_workflow_consumes_late_queued_terminal_before_next_start(self):
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {"allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"]}
                },
                "selection": {
                    "tool": {"policy": "exact_match", "product_instance_uri": "Tool_1"},
                    "joining_processes": {"job": {"policy": "exact_match", "joining_process_id": "Job_1"}},
                },
                "workflow_execution": {"max_start_invocations": 6},
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(), MagicMock(), 2, profile, ns_ijt=2, subscription_client=MagicMock()
        )
        process = MagicMock(JoiningProcessId="Job_1", JoiningProcessOriginId="")
        process.JoiningProcessMetaData.Classification = JoiningProcessClassification.JOB
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._get_joining_process_list = AsyncMock(return_value=[process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._start_selected_joining = AsyncMock(return_value=True)

        terminal = MagicMock(
            ResultMetaData=MagicMock(
                Classification=ResultClassification.JOB_RESULT,
                IsPartial=False,
                ResultState=1,
            )
        )
        collector = MagicMock()
        collector.__aenter__ = AsyncMock(return_value=collector)
        collector.__aexit__ = AsyncMock(return_value=None)
        collector.discard_pending.return_value = 0
        collector.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=True)
        )
        collector.collect_pending_terminal.return_value = terminal
        collector.collect_progression = AsyncMock(
            return_value=ResultProgression(
                classification=ResultClassification.JOB_RESULT,
                final_result=terminal,
                all_results=(terminal,),
            )
        )

        with patch("helpers.result_collector.ResultCollector", return_value=collector):
            outcome = await trigger._run_workflow(6, classification="job")

        assert outcome.triggered is True
        assert outcome.starts_issued == 1
        assert trigger._start_selected_joining.await_count == 1
        collector.discard_pending.assert_called_once_with()
        collector.collect_pending_terminal.assert_called_once()

    @pytest.mark.asyncio
    async def test_multi_operation_result_wait_uses_workflow_timeout_not_passive_timeout(self):
        """Regression: an accepted remote start must be given the workflow result
        completion budget, never the short passive trigger observation budget."""
        profile = build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {"allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining"]}
                },
                "selection": {
                    "tool": {"policy": "exact_match", "product_instance_uri": "Tool_1"},
                    "joining_process": {"policy": "exact_match", "joining_process_id": "Job_1"},
                },
                "triggers": {"result": {"mode": "start_selected_joining", "timeout_seconds": 5}},
                "workflow_execution": {
                    "max_start_invocations": 2,
                    "expected_results": {"timeout_seconds": 60},
                },
            }
        )
        trigger = StartSelectedJoiningResultTrigger(
            MagicMock(), MagicMock(), 2, profile, ns_ijt=2, subscription_client=MagicMock()
        )
        assert trigger.passive_observation_timeout_s == 5
        assert trigger.active_result_timeout_s == 60

        proc = MagicMock()
        proc.JoiningProcessId = "Job_1"
        proc.JoiningProcessOriginId = ""
        proc.AssociatedEntities = []
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._get_joining_process_list = AsyncMock(return_value=[proc])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._start_selected_joining = AsyncMock(return_value=True)

        mock_collector = MagicMock()
        mock_collector.__aenter__ = AsyncMock(return_value=mock_collector)
        mock_collector.__aexit__ = AsyncMock(return_value=None)
        mock_collector.discard_pending = MagicMock(return_value=None)
        mock_collector.collect_pending_terminal = MagicMock(return_value=None)
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=True)
        )

        with patch("helpers.result_collector.ResultCollector", return_value=mock_collector):
            await trigger._run_workflow(2, classification="single")

        for call in mock_collector.collect_correlated_operation_outcome.await_args_list:
            assert call.kwargs["operation_timeout_s"] == 60


class TestTargetServerTriggerTimeoutBudgets:
    def _profile(self, result_mode="manual_trigger"):
        return build_execution_profile(
            {
                "schema_version": 1,
                "triggers": {
                    "result": {"mode": result_mode, "timeout_seconds": 12},
                    "event": {"mode": "manual_trigger", "timeout_seconds": 8},
                },
                "workflow_execution": {"expected_results": {"timeout_seconds": 90}},
            }
        )

    def test_manual_result_trigger_uses_unified_operator_deadline(self):
        trigger = ManualResultTrigger(self._profile())
        assert trigger.passive_observation_timeout_s == 12
        assert trigger.active_result_timeout_s == 60

    @pytest.mark.asyncio
    async def test_manual_result_trigger_abort_and_reset(self):
        trigger = ManualResultTrigger(build_preset("manual_trigger").to_execution_profile())
        abort_outcome = TargetServerTriggerOutcome(
            triggered=True,
            method="AbortJoiningProcess",
            trigger_mode="start_selected_joining",
        )
        reset_outcome = TargetServerTriggerOutcome(
            triggered=True,
            method="ResetJoiningProcess",
            trigger_mode="start_selected_joining",
        )
        with patch.object(trigger, "_run_abort_workflow", new=AsyncMock(return_value=abort_outcome)) as abort_workflow:
            res_abort = await trigger.trigger_abort_job()
        with patch.object(trigger, "_run_reset_workflow", new=AsyncMock(return_value=reset_outcome)) as reset_workflow:
            res_reset = await trigger.trigger_reset_job()

        assert res_abort.triggered is True
        assert isinstance(res_abort, TargetServerTriggerOutcome)
        assert res_abort.trigger_mode == "manual_trigger"
        abort_workflow.assert_awaited_once()
        assert res_reset.triggered is True
        assert isinstance(res_reset, TargetServerTriggerOutcome)
        assert res_reset.trigger_mode == "manual_trigger"
        reset_workflow.assert_awaited_once()

    def test_manual_event_trigger_uses_profile_event_budget(self):
        trigger = ManualEventTrigger(self._profile())
        assert trigger.passive_observation_timeout_s == 8
        assert trigger.active_event_timeout_s == 8

    def test_start_selected_joining_trigger_separates_the_two_budgets(self):
        profile = self._profile("start_selected_joining")
        trigger = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
        assert trigger.passive_observation_timeout_s == 12
        assert trigger.active_result_timeout_s == 90


# ---------------------------------------------------------------------------
# Abort and Reset Workflows
# ---------------------------------------------------------------------------


class TestAbortAndResetWorkflows:
    @pytest.fixture
    def profile(self):
        return build_execution_profile(
            {
                "schema_version": 1,
                "cu_execution": {
                    "state_changing_methods": {
                        "allowed_methods": [
                            "SelectJoiningProcess",
                            "StartSelectedJoining",
                            "AbortJoiningProcess",
                            "ResetJoiningProcess",
                            "EnableAsset",
                        ]
                    },
                    "extension_fields": {"allow_destructive_methods": True},
                },
                "triggers": {"result": {"mode": "start_selected_joining"}},
                "workflow_execution": {
                    "approved_workflows": ["remote_abort_job", "remote_reset_job"],
                    "allow_discovered_processes": True,
                    "expected_results": {"reject_ok_evaluation_on_abort": True},
                },
                "selection": {
                    "tool": {
                        "policy": "exact_match",
                        "product_instance_uri": "urn:tool:1",
                    },
                    "joining_process": {
                        "policy": "first_ready",
                    },
                },
            }
        )

    @pytest.fixture
    def trigger(self, profile):
        client = MagicMock()
        sub_client = MagicMock()
        return StartSelectedJoiningResultTrigger(client, MagicMock(), 2, profile, subscription_client=sub_client)

    @pytest.mark.asyncio
    async def test_abort_workflow_permission_check(self, profile):
        raw = {
            "schema_version": 1,
            "cu_execution": {"state_changing_methods": {"allowed_methods": ["SelectJoiningProcess"]}},
            "triggers": {"result": {"mode": "start_selected_joining"}},
        }
        t = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, build_execution_profile(raw))
        outcome = await t._run_abort_workflow()
        assert outcome.triggered is False
        assert "not in the allowed" in str(outcome.skip_reason)
        outcome_reset = await t._run_reset_workflow()
        assert outcome_reset.triggered is False
        assert "not in the allowed" in str(outcome_reset.skip_reason)

    @pytest.mark.asyncio
    async def test_abort_and_reset_not_in_approved_workflows(self):
        raw = {
            "schema_version": 1,
            "cu_execution": {
                "state_changing_methods": {
                    "allowed_methods": [
                        "SelectJoiningProcess",
                        "StartSelectedJoining",
                        "AbortJoiningProcess",
                        "ResetJoiningProcess",
                    ]
                }
            },
            "triggers": {"result": {"mode": "start_selected_joining"}},
            "workflow_execution": {"approved_workflows": []},
        }
        t = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, build_execution_profile(raw))
        outcome_abort = await t.trigger_abort_job()
        assert outcome_abort.triggered is False
        assert "is not listed in workflows.approved" in str(outcome_abort.skip_reason)

        outcome_reset = await t.trigger_reset_job()
        assert outcome_reset.triggered is False
        assert "is not listed in workflows.approved" in str(outcome_reset.skip_reason)

    @pytest.mark.asyncio
    async def test_abort_and_reset_recheck_destructive_approval_at_runtime(self, trigger):
        trigger._profile.cu_execution.extension_fields["allow_destructive_methods"] = False
        trigger._run_abort_workflow = AsyncMock()
        trigger._run_reset_workflow = AsyncMock()

        abort = await trigger.trigger_abort_job()
        reset = await trigger.trigger_reset_job()

        assert abort.triggered is False
        assert reset.triggered is False
        assert "runtime destructive-operation approval" in str(abort.skip_reason)
        assert "runtime destructive-operation approval" in str(reset.skip_reason)
        trigger._run_abort_workflow.assert_not_awaited()
        trigger._run_reset_workflow.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_abort_workflow_success(self, trigger):
        from helpers.namespaces import ResultState

        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._ensure_tool_enabled = AsyncMock(return_value=True)

        job_process = MagicMock()
        job_process.JoiningProcessMetaData = SimpleNamespace(Classification=5)
        job_process.JoiningProcessIdentification = SimpleNamespace(JoiningProcessId="Job_1")
        job_process.JoiningProcessIdentificationOrigin = SimpleNamespace(JoiningProcessOriginId="Job_Origin_1")
        job_process.SelectionName = []

        trigger._get_joining_process_list = AsyncMock(return_value=[job_process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._make_process_identification = MagicMock(return_value=MagicMock(JoiningProcessId="Job_1"))
        trigger._start_selected_joining = AsyncMock(return_value=True)
        trigger._resolve_ijt_namespace_index = AsyncMock(return_value=2)
        trigger._method_succeeded = MagicMock(return_value=True)

        terminal_mock = MagicMock()
        terminal_mock.ResultMetaData = MagicMock(Classification=4, IsPartial=False, ResultState=ResultState.ABORTED)

        mock_collector = MagicMock()
        mock_collector.__aenter__ = AsyncMock(return_value=mock_collector)
        mock_collector.__aexit__ = AsyncMock(return_value=None)
        mock_collector.discard_pending = MagicMock(return_value=None)
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            side_effect=[
                CorrelatedOperationOutcome(operation_confirmed=True, operation_result=MagicMock()),
                CorrelatedOperationOutcome(operation_confirmed=True, terminal_result=terminal_mock),
            ]
        )

        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=True)),
        ):
            outcome = await trigger.trigger_abort_job()

        assert outcome.triggered is True
        assert outcome.method == "AbortJoiningProcess"

    @pytest.mark.asyncio
    async def test_abort_workflow_batch_fallback(self, trigger):
        from helpers.namespaces import ResultState

        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._ensure_tool_enabled = AsyncMock(return_value=True)

        batch_process = MagicMock()
        batch_process.JoiningProcessMetaData = SimpleNamespace(Classification=4)
        batch_process.JoiningProcessIdentification = SimpleNamespace(JoiningProcessId="Batch_1")
        batch_process.JoiningProcessIdentificationOrigin = SimpleNamespace(JoiningProcessOriginId="Batch_Origin_1")
        batch_process.SelectionName = []

        trigger._get_joining_process_list = AsyncMock(return_value=[batch_process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._make_process_identification = MagicMock(return_value=MagicMock(JoiningProcessId="Batch_1"))
        trigger._start_selected_joining = AsyncMock(return_value=True)
        trigger._resolve_ijt_namespace_index = AsyncMock(return_value=2)
        trigger._method_succeeded = MagicMock(return_value=True)

        terminal_mock = MagicMock()
        terminal_mock.ResultMetaData = MagicMock(Classification=3, IsPartial=False, ResultState=ResultState.ABORTED)

        mock_collector = MagicMock()
        mock_collector.__aenter__ = AsyncMock(return_value=mock_collector)
        mock_collector.__aexit__ = AsyncMock(return_value=None)
        mock_collector.discard_pending = MagicMock(return_value=None)
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            side_effect=[
                CorrelatedOperationOutcome(operation_confirmed=True, operation_result=MagicMock()),
                CorrelatedOperationOutcome(operation_confirmed=True, terminal_result=terminal_mock),
            ]
        )

        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=True)),
        ):
            outcome = await trigger._run_abort_workflow()

        assert outcome.triggered is True
        assert outcome.method == "AbortJoiningProcess"

    @pytest.mark.asyncio
    async def test_reset_workflow_success(self, trigger):
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")

        job_process = SimpleNamespace(
            JoiningProcessId="Job_1",
            JoiningProcessOriginId="Job_Origin_1",
            JoiningProcessMetaData=SimpleNamespace(Classification=5),
            AssociatedEntities=[],
        )

        trigger._get_joining_process_list = AsyncMock(return_value=[job_process])
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._make_process_identification = MagicMock(return_value=MagicMock(JoiningProcessId="Job_1"))
        trigger._resolve_ijt_namespace_index = AsyncMock(return_value=2)
        trigger._start_selected_joining = AsyncMock(return_value=True)
        trigger._method_succeeded = MagicMock(return_value=True)

        mock_collector = MagicMock()
        mock_collector.__aenter__ = AsyncMock(return_value=mock_collector)
        mock_collector.__aexit__ = AsyncMock(return_value=None)
        mock_collector.discard_pending = MagicMock(return_value=None)
        first_result = SimpleNamespace(
            ResultMetaData=SimpleNamespace(ResultId="result-1", SequenceNumber=1, StepId="step-1")
        )
        restarted_result = SimpleNamespace(
            ResultMetaData=SimpleNamespace(ResultId="result-2", SequenceNumber=2, StepId="step-1")
        )
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            side_effect=[
                CorrelatedOperationOutcome(operation_confirmed=True, operation_result=first_result),
                CorrelatedOperationOutcome(operation_confirmed=True, operation_result=restarted_result),
            ]
        )
        parent = SimpleNamespace(
            ResultMetaData=SimpleNamespace(ResultId="owned-parent", Classification=4, IsPartial=False, ResultState=1),
            References=[SimpleNamespace(ResultId="result-2")],
        )
        mock_collector.capture_pending.return_value = ResultEventCapture()
        mock_collector.collect_progression = AsyncMock(
            return_value=ResultProgression(
                classification=4,
                final_result=parent,
                all_results=(first_result, restarted_result, parent),
            )
        )

        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=True)),
        ):
            outcome = await trigger.trigger_reset_job()

        assert outcome.triggered is True
        assert outcome.method == "ResetJoiningProcess"
        assert outcome.operation_count == 2
        assert outcome.starts_issued == 2
        assert outcome.results_confirmed == 2

    @pytest.mark.asyncio
    async def test_trigger_job_remains_pure(self, profile):
        raw_abort = {
            "schema_version": 1,
            "cu_execution": {
                "state_changing_methods": {
                    "allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining", "AbortJoiningProcess"]
                },
                "extension_fields": {"allow_destructive_methods": True},
            },
            "triggers": {"result": {"mode": "start_selected_joining"}},
            "workflow_execution": {"approved_workflows": ["remote_abort_job", "remote_reset_job"]},
        }
        t_pure = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, build_execution_profile(raw_abort))
        t_pure._trigger_operations = AsyncMock(
            return_value=TargetServerTriggerOutcome(triggered=True, method="StartSelectedJoining")
        )
        t_pure._run_abort_workflow = AsyncMock(
            return_value=TargetServerTriggerOutcome(triggered=True, method="AbortJoiningProcess")
        )

        outcome = await t_pure.trigger_job()
        assert outcome.triggered is True
        assert t_pure._trigger_operations.await_count == 1
        assert t_pure._run_abort_workflow.await_count == 0

    @pytest.mark.asyncio
    async def test_abort_and_reset_workflow_edge_cases(self, trigger):
        from asyncua import ua

        def _result(result_id="", sequence_number=None, step_id=""):
            return SimpleNamespace(
                ResultMetaData=SimpleNamespace(
                    ResultId=result_id,
                    SequenceNumber=sequence_number,
                    StepId=step_id,
                )
            )

        valid_before = _result("before", 1, "step-1")
        valid_after = _result("after", 2, "step-1")
        assert trigger._same_reset_step_evidence(valid_before, valid_after) == (True, "", False)
        variant_before = _result(
            ua.Variant("before", ua.VariantType.String),
            ua.Variant(1, ua.VariantType.UInt32),
            ua.Variant("step-1", ua.VariantType.String),
        )
        assert trigger._same_reset_step_evidence(variant_before, valid_after) == (True, "", False)
        assert "ResultId" in trigger._same_reset_step_evidence(_result(), valid_after)[1]
        assert "repeated" in trigger._same_reset_step_evidence(valid_before, _result("before", 2, "step-1"))[1]
        missing_step = trigger._same_reset_step_evidence(valid_before, _result("after", 2))
        assert "StepId is unavailable" in missing_step[1]
        assert missing_step[2] is True
        assert "reported StepId" in trigger._same_reset_step_evidence(valid_before, _result("after", 2, "step-2"))[1]
        assert (
            "must be an integer" in trigger._same_reset_step_evidence(valid_before, _result("after", True, "step-1"))[1]
        )
        assert "did not advance" in trigger._same_reset_step_evidence(valid_before, _result("after", 1, "step-1"))[1]
        assert (
            "required to order" in trigger._same_reset_step_evidence(valid_before, _result("after", None, "step-1"))[1]
        )

        trigger._resolve_ijt_namespace_index = AsyncMock(return_value=2)
        # Case 1: jpm_node is None
        trigger._get_joining_process_management = AsyncMock(return_value=None)
        res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "JoiningProcessManagement" in str(res_abort.skip_reason)
        res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "JoiningProcessManagement" in str(res_reset.skip_reason)

        # Case 2: enable tool fails
        trigger._get_joining_process_management = AsyncMock(return_value=MagicMock())
        trigger._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
        trigger._ensure_tool_enabled = AsyncMock(return_value=False)
        trigger._last_method_failure = "Tool error"
        res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "EnableAsset failed" in str(res_abort.skip_reason)

        # Case 3: no processes returned
        trigger._ensure_tool_enabled = AsyncMock(return_value=True)
        trigger._get_joining_process_list = AsyncMock(return_value=[])
        res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "No joining processes" in str(res_abort.skip_reason)
        res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "No joining processes" in str(res_reset.skip_reason)

        # Case 4: no job/batch process found
        prog_process = MagicMock()
        prog_process.JoiningProcessMetaData = SimpleNamespace(Classification=2)
        trigger._get_joining_process_list = AsyncMock(return_value=[prog_process])
        res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "No Job or Batch" in str(res_abort.skip_reason)
        res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "No Job or Batch" in str(res_reset.skip_reason)

        # Case 5: select joining process fails
        job_process = MagicMock()
        job_process.JoiningProcessMetaData = SimpleNamespace(Classification=5)
        job_process.JoiningProcessIdentification = SimpleNamespace(JoiningProcessId="Job_1")
        job_process.JoiningProcessIdentificationOrigin = SimpleNamespace(JoiningProcessOriginId="Job_Origin_1")
        job_process.SelectionName = []
        trigger._get_joining_process_list = AsyncMock(return_value=[job_process])
        trigger._select_joining_process = AsyncMock(return_value=False)
        res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "SelectJoiningProcess failed" in str(res_abort.skip_reason)
        res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "SelectJoiningProcess failed" in str(res_reset.skip_reason)

        # Case 6: identification is None
        trigger._select_joining_process = AsyncMock(return_value=True)
        trigger._make_process_identification = MagicMock(return_value=None)
        res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "IdentificationDataType is unavailable" in str(res_abort.skip_reason)
        res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "IdentificationDataType is unavailable" in str(res_reset.skip_reason)

        # Case 7: subscription client is None
        trigger._make_process_identification = MagicMock(return_value=MagicMock())
        trigger._subscription_client = None
        res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "subscription client" in str(res_abort.skip_reason)
        res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "subscription client" in str(res_reset.skip_reason)

        # Case 8: start selected joining fails on step 1 of abort
        trigger._subscription_client = MagicMock()
        trigger._start_selected_joining = AsyncMock(return_value=False)
        mock_c = MagicMock()
        mock_c.__aenter__ = AsyncMock(return_value=mock_c)
        mock_c.__aexit__ = AsyncMock(return_value=None)
        mock_c.discard_pending = MagicMock(return_value=None)
        with patch("helpers.result_collector.ResultCollector", return_value=mock_c):
            res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "StartSelectedJoining failed on step 1" in str(res_abort.skip_reason)

        # Case 8b: start selected joining fails on step 1 of reset
        trigger._start_selected_joining = AsyncMock(return_value=False)
        with patch("helpers.result_collector.ResultCollector", return_value=mock_c):
            res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "StartSelectedJoining failed on step 1" in str(res_reset.skip_reason)

        # Case 8c: step 1 times out before abort
        trigger._start_selected_joining = AsyncMock(return_value=True)
        mock_c.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=False)
        )
        with patch("helpers.result_collector.ResultCollector", return_value=mock_c):
            res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "Step 1 operation timed out" in str(res_abort.skip_reason)

        # Case 8d: parent completed before abort could be issued
        mock_c.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(
                operation_confirmed=True,
                latest_result=MagicMock(),
                terminal_result=MagicMock(),
            )
        )
        with patch("helpers.result_collector.ResultCollector", return_value=mock_c):
            res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "Process completed before abort could be issued" in str(res_abort.skip_reason)

        # Case 8e: step 1 times out before reset
        mock_c.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=False)
        )
        with patch("helpers.result_collector.ResultCollector", return_value=mock_c):
            res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "Step 1 operation timed out" in str(res_reset.skip_reason)

        # Case 8f: parent completed before reset could be issued
        mock_c.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(
                operation_confirmed=True,
                latest_result=MagicMock(),
                terminal_result=MagicMock(),
            )
        )
        with patch("helpers.result_collector.ResultCollector", return_value=mock_c):
            res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "Process completed before reset could be issued" in str(res_reset.skip_reason)

        # Case 9: abort RPC call fails
        mock_collector = MagicMock()
        mock_collector.__aenter__ = AsyncMock(return_value=mock_collector)
        mock_collector.__aexit__ = AsyncMock(return_value=None)
        mock_collector.discard_pending = MagicMock(return_value=None)
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=True, operation_result=MagicMock())
        )
        trigger._method_succeeded = MagicMock(return_value=False)
        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=False)),
        ):
            res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "AbortJoiningProcess call failed" in str(res_abort.skip_reason)

        # Case 9b: abort terminal result times out or wrong state
        trigger._method_succeeded = MagicMock(return_value=True)
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            side_effect=[
                CorrelatedOperationOutcome(operation_confirmed=True, operation_result=MagicMock()),
                CorrelatedOperationOutcome(operation_confirmed=False, terminal_result=None),
            ]
        )
        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=True)),
        ):
            res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "expected terminal aborted result" in str(res_abort.skip_reason)

        # Case 9c: aborted result was evaluated as OK (1) -> rejected
        terminal_ok = SimpleNamespace(
            ResultMetaData=SimpleNamespace(Classification=4, IsPartial=False, ResultState=3, ResultEvaluation=1)
        )
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            side_effect=[
                CorrelatedOperationOutcome(operation_confirmed=True, operation_result=MagicMock()),
                CorrelatedOperationOutcome(operation_confirmed=True, terminal_result=terminal_ok),
            ]
        )
        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=True)),
        ):
            res_abort = await trigger.trigger_abort_job()
        assert res_abort.triggered is False
        assert "evaluated as OK" in str(res_abort.skip_reason)

        # Case 10: reset RPC call fails
        trigger._method_succeeded = MagicMock(return_value=False)
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            return_value=CorrelatedOperationOutcome(operation_confirmed=True, operation_result=MagicMock())
        )
        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=False)),
        ):
            res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "ResetJoiningProcess call failed" in str(res_reset.skip_reason)

        # Case 10b: reset restart start fails
        trigger._method_succeeded = MagicMock(return_value=True)
        trigger._start_selected_joining = AsyncMock(side_effect=[True, False])
        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=True)),
        ):
            res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "Post-reset restart failed" in str(res_reset.skip_reason)

        # Case 10c: reset restart times out
        trigger._start_selected_joining = AsyncMock(return_value=True)
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            side_effect=[
                CorrelatedOperationOutcome(operation_confirmed=True, operation_result=MagicMock()),
                CorrelatedOperationOutcome(operation_confirmed=False),
            ]
        )
        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=True)),
        ):
            res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "Post-reset restart timed out" in str(res_reset.skip_reason)

        # Case 10d: reset restart completes parent prematurely
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            side_effect=[
                CorrelatedOperationOutcome(operation_confirmed=True, operation_result=MagicMock()),
                CorrelatedOperationOutcome(
                    operation_confirmed=True, latest_result=MagicMock(), terminal_result=MagicMock()
                ),
            ]
        )
        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=True)),
        ):
            res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert "completed parent sequence prematurely" in str(res_reset.skip_reason)

        # Case 10e: reset succeeds but optional StepId evidence is unavailable
        mock_collector.collect_correlated_operation_outcome = AsyncMock(
            side_effect=[
                CorrelatedOperationOutcome(operation_confirmed=True, operation_result=valid_before),
                CorrelatedOperationOutcome(
                    operation_confirmed=True,
                    operation_result=_result("after", 2),
                ),
            ]
        )
        with (
            patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
            patch("helpers.method_caller.find_and_call_method", return_value=MethodCallResult(success=True)),
        ):
            res_reset = await trigger.trigger_reset_job()
        assert res_reset.triggered is False
        assert res_reset.inconclusive is True
        assert "StepId is unavailable" in str(res_reset.skip_reason)

    @pytest.mark.asyncio
    async def test_trigger_defensive_coverage_branches(self, trigger):
        from dataclasses import replace

        # 1. line 278: owns_result_subscription
        assert trigger.owns_result_subscription is True

        # 2. line 335: _result_matches_context with only origin
        entity_tool = MagicMock(EntityId="urn:tool:1", EntityOriginId="")
        entity_proc = MagicMock(EntityId="process-1", EntityOriginId="origin-only")
        res_meta = MagicMock(AssociatedEntities=[entity_tool, entity_proc])
        res_data = MagicMock(ResultMetaData=res_meta)
        assert (
            trigger._result_matches_context(
                res_data,
                piu="urn:tool:1",
                joining_process_id="",
                joining_process_origin_id="origin-only",
            )
            is True
        )
        assert (
            trigger._result_matches_context(
                res_data,
                piu="urn:tool:1",
                joining_process_id="",
                joining_process_origin_id="wrong-origin",
            )
            is False
        )

        # 3. line 879: trigger_counter_effect index out of bounds
        orig_profile = trigger._profile
        trigger._profile = replace(
            orig_profile,
            workflow_execution=replace(
                orig_profile.workflow_execution,
                approved_workflows=("counter_intervention",),
            ),
        )
        try:
            res_bounds = await trigger.trigger_counter_effect(999)
            assert res_bounds.triggered is False
            assert "No counter-effect scenario exists" in res_bounds.skip_reason
        finally:
            trigger._profile = orig_profile

        # 4. lines 791, 801, 823, 841: reset_all_identifiers defensive paths
        profile_reset_all = replace(
            orig_profile,
            workflow_execution=replace(
                orig_profile.workflow_execution,
                approved_workflows=("reset_all_identifiers",),
            ),
            cu_execution=replace(
                orig_profile.cu_execution,
                identifier_workflows=replace(
                    orig_profile.cu_execution.identifier_workflows,
                    allow_reset_all=True,
                ),
            ),
        )
        # line 791: not allowed
        profile_disallowed = replace(
            profile_reset_all,
            cu_execution=replace(
                profile_reset_all.cu_execution,
                state_changing_methods=replace(
                    profile_reset_all.cu_execution.state_changing_methods,
                    allowed_methods=(),
                ),
            ),
        )
        trigger._profile = profile_disallowed
        try:
            res = await trigger.reset_all_identifiers()
            assert res.triggered is False
            assert "not authorized" in res.skip_reason

            # line 801: method_set is None
            profile_allowed = replace(
                profile_reset_all,
                cu_execution=replace(
                    profile_reset_all.cu_execution,
                    state_changing_methods=replace(
                        profile_reset_all.cu_execution.state_changing_methods,
                        allowed_methods=(BN.RESET_IDENTIFIERS,),
                    ),
                ),
            )
            trigger._profile = profile_allowed
            with patch.object(trigger, "_get_asset_method_set", AsyncMock(return_value=None)):
                res = await trigger.reset_all_identifiers()
                assert res.triggered is False
                assert "unavailable" in res.skip_reason

            # line 823: reset fails
            mock_ms = MagicMock()
            with (
                patch.object(trigger, "_get_asset_method_set", AsyncMock(return_value=mock_ms)),
                patch.object(trigger, "_resolve_tool_piu", AsyncMock(return_value="urn:tool:1")),
                patch.object(trigger, "_resolve_ijt_namespace_index", AsyncMock(return_value=1)),
                patch(
                    "helpers.method_caller.find_and_call_method",
                    AsyncMock(return_value=MethodCallResult(success=False, error="BadError")),
                ),
            ):
                res = await trigger.reset_all_identifiers()
                assert res.triggered is False
                assert "ResetAll ResetIdentifiers failed" in res.skip_reason

            # line 841: after verification fails or has non-empty output
            with (
                patch.object(trigger, "_get_asset_method_set", AsyncMock(return_value=mock_ms)),
                patch.object(trigger, "_resolve_tool_piu", AsyncMock(return_value="urn:tool:1")),
                patch.object(trigger, "_resolve_ijt_namespace_index", AsyncMock(return_value=1)),
                patch(
                    "helpers.method_caller.find_and_call_method",
                    AsyncMock(
                        side_effect=[
                            MethodCallResult(success=True, output=[]),
                            MethodCallResult(success=True, output=["remaining-id"]),
                        ]
                    ),
                ),
            ):
                res = await trigger.reset_all_identifiers()
                assert res.triggered is False
                assert "did not verify an empty identifier state" in res.skip_reason
        finally:
            trigger._profile = orig_profile

        # 5. line 761: run_identifier_round_trip cleanup verification not verified
        profile_rt = replace(
            orig_profile,
            workflow_execution=replace(
                orig_profile.workflow_execution,
                approved_workflows=("text_identifier_round_trip",),
            ),
            cu_execution=replace(
                orig_profile.cu_execution,
                state_changing_methods=replace(
                    orig_profile.cu_execution.state_changing_methods,
                    allowed_methods=(
                        "SendTextIdentifiers",
                        "SendIdentifiers",
                        "ResetIdentifiers",
                    ),
                ),
                identifier_workflows=replace(
                    orig_profile.cu_execution.identifier_workflows,
                    enabled=True,
                ),
            ),
        )
        trigger._profile = profile_rt
        try:
            with (
                patch.object(trigger, "_resolve_tool_piu", AsyncMock(return_value="urn:tool:1")),
                patch.object(trigger, "_get_asset_method_set", AsyncMock(return_value=MagicMock())),
                patch.object(trigger, "_resolve_ijt_namespace_index", AsyncMock(return_value=1)),
                patch(
                    "helpers.identifier_utils.contains_identifier",
                    side_effect=[True, True, True],
                ),
                patch(
                    "helpers.method_caller.find_and_call_method",
                    AsyncMock(
                        side_effect=[
                            MethodCallResult(success=True, output=[]),  # send
                            MethodCallResult(success=True, output=[]),  # get (read_back)
                            MethodCallResult(success=True, output=[]),  # reset
                            MethodCallResult(success=True, output=[]),  # get (after)
                            MethodCallResult(success=True, output=[]),  # final_reset
                            MethodCallResult(success=True, output=[]),  # final_after
                        ]
                    ),
                ),
            ):
                res_rt = await trigger.run_identifier_round_trip(structured=False)
                assert res_rt.triggered is False
                assert "Final selective cleanup could not be verified" in res_rt.skip_reason
        finally:
            trigger._profile = orig_profile

        # 6. line 1373: get_reusable_progression when operation_count is None
        profile_proc = replace(
            orig_profile,
            workflow_execution=replace(
                orig_profile.workflow_execution,
                evidence_reuse=replace(
                    orig_profile.workflow_execution.evidence_reuse,
                    enabled=True,
                ),
                max_start_invocations_by_result_classification={"single": 3},
                max_start_invocations=5,
            ),
        )
        trigger._profile = profile_proc
        try:
            with (
                patch.object(trigger, "_get_joining_process_management", AsyncMock(return_value=MagicMock())),
                patch.object(trigger, "_resolve_tool_piu", AsyncMock(return_value="urn:tool:1")),
                patch.object(
                    trigger, "_get_joining_process_list", AsyncMock(return_value=[{"JoiningProcessId": "p1"}])
                ),
                patch.object(trigger, "_choose_joining_processes", return_value=[{"JoiningProcessId": "p1"}]),
            ):
                proc_out = await trigger.get_reusable_progression(1, operation_count=None)
                assert proc_out is None
        finally:
            trigger._profile = orig_profile


@pytest.mark.asyncio
@pytest.mark.parametrize("observed_abort_state", [3, 4])
@pytest.mark.parametrize("queued_abort", [False, True])
async def test_abort_workflow_correlates_virtual_station_and_accepts_configured_abort_states(
    observed_abort_state, queued_abort
):
    """A Job without TOOL uses VIRTUAL_STATION + JOB and accepts configured abort states."""
    from helpers.result_collector import ResultEventCapture
    from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE

    _RUN_SCOPED_EVIDENCE.clear()
    raw = {
        "schema_version": 1,
        "target": {"endpoint": "opc.tcp://controller.example:40451"},
        "triggers": {"result": {"mode": "start_selected_joining"}},
        "workflow_execution": {
            "allow_discovered_processes": True,
            "approved_workflows": ["remote_abort_job"],
            "expected_results": {
                "classification": "job",
                "intermediate_classifications": ["single", "batch", "intervention"],
                "expected_abort_result_states": [3, 4],
                "associated_entities": [
                    {
                        "classification": "intervention",
                        "context": "counter_intervention",
                        "required": [],
                        "optional": ["TOOL", "CONTROLLER", "VIRTUAL_STATION"],
                    },
                    {
                        "classification": "job",
                        "context": "counter_intervention",
                        "required": [],
                        "optional": ["TOOL", "CONTROLLER", "VIRTUAL_STATION"],
                    },
                ],
            },
        },
        "cu_execution": {
            "state_changing_methods": {
                "allowed_methods": ["SelectJoiningProcess", "StartSelectedJoining", "AbortJoiningProcess"]
            },
            "extension_fields": {"allow_destructive_methods": True},
        },
    }
    profile = build_execution_profile(raw)
    trig = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile, subscription_client=MagicMock())
    trig._resolve_ijt_namespace_index = AsyncMock(return_value=2)
    trig._get_joining_process_management = AsyncMock(return_value=MagicMock())
    trig._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")
    job_proc = SimpleNamespace(
        JoiningProcessMetaData=SimpleNamespace(Classification=5),
        JoiningProcessIdentification=SimpleNamespace(JoiningProcessId="job-uuid-1"),
        JoiningProcessIdentificationOrigin=SimpleNamespace(JoiningProcessOriginId="job-origin-1"),
        SelectionName=[],
    )
    trig._get_joining_process_list = AsyncMock(return_value=[job_proc])
    trig._select_joining_process = AsyncMock(return_value=True)
    trig._make_process_identification = MagicMock(return_value=MagicMock())
    trig._start_selected_joining = AsyncMock(return_value=True)

    step1_single = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            ResultId="single-1",
            Classification=1,
            IsPartial=False,
            ResultState=1,
            AssociatedEntities=[
                SimpleNamespace(EntityType=4, EntityId="urn:tool:1", EntityOriginId=""),
                SimpleNamespace(EntityType=41, EntityId="urn:vs:1", EntityOriginId=""),
                SimpleNamespace(EntityType=28, EntityId="job-uuid-1", EntityOriginId="job-origin-1"),
            ],
        )
    )
    aborted_intervention = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            ResultId="intv-1",
            Classification=6,
            IsPartial=False,
            ResultState=1,
            AssociatedEntities=[
                SimpleNamespace(EntityType=41, EntityId="urn:vs:1", EntityOriginId=""),
                SimpleNamespace(EntityType=28, EntityId="job-uuid-1", EntityOriginId="job-origin-1"),
            ],
        )
    )
    aborted_job_no_tool = SimpleNamespace(
        ResultMetaData=SimpleNamespace(
            ResultId="job-res-1",
            Classification=4,
            IsPartial=False,
            ResultState=observed_abort_state,
            ResultEvaluation=2,
            AssociatedEntities=[
                SimpleNamespace(EntityType=41, EntityId="urn:vs:1", EntityOriginId=""),
                SimpleNamespace(EntityType=28, EntityId="job-uuid-1", EntityOriginId="job-origin-1"),
            ],
        )
    )

    captured_predicates = []

    async def fake_collect(**kwargs):
        captured_predicates.append(kwargs["predicate"])
        if len(captured_predicates) == 1:
            return CorrelatedOperationOutcome(operation_confirmed=True, operation_result=step1_single)
        pred = kwargs["predicate"]
        assert pred(aborted_job_no_tool) is True
        return CorrelatedOperationOutcome(
            operation_confirmed=True, terminal_result=None if queued_abort else aborted_job_no_tool
        )

    mock_collector = MagicMock()
    mock_collector.__aenter__ = AsyncMock(return_value=mock_collector)
    mock_collector.__aexit__ = AsyncMock(return_value=None)
    mock_collector.discard_pending = MagicMock(return_value=None)
    mock_collector.collect_correlated_operation_outcome = AsyncMock(side_effect=fake_collect)
    mock_collector.collect_pending_terminal.side_effect = [None, aborted_job_no_tool]
    mock_collector.capture_pending = MagicMock(
        side_effect=[
            ResultEventCapture(all_results=(step1_single,)),
            ResultEventCapture(all_results=(step1_single,)),
            ResultEventCapture(all_results=(step1_single, aborted_intervention, aborted_job_no_tool)),
            ResultEventCapture(all_results=(step1_single, aborted_intervention, aborted_job_no_tool)),
        ]
    )

    with (
        patch("helpers.result_collector.ResultCollector", return_value=mock_collector),
        patch("helpers.method_caller.find_and_call_method", AsyncMock(return_value=MethodCallResult(success=True))),
    ):
        outcome = await trig.trigger_abort_job()

    assert outcome.triggered is True
    assert isinstance(outcome, TargetServerTriggerOutcome)
    assert outcome.process_settled is True
    assert mock_collector.collect_pending_terminal.call_count == (2 if queued_abort else 1)
    assert _RUN_SCOPED_EVIDENCE.unfinished("opc.tcp://controller.example:40451", "urn:tool:1") is None
    assert _RUN_SCOPED_EVIDENCE.terminal_failure("opc.tcp://controller.example:40451", "urn:tool:1") is None


@pytest.mark.asyncio
async def test_select_process_event_switches_away_from_active_program():
    """trigger_select_process_event picks a different program when Program 1 is already active."""
    from helpers.target_server_triggers import _RUN_SCOPED_EVIDENCE

    _RUN_SCOPED_EVIDENCE.clear()
    profile = build_execution_profile(
        {
            "schema_version": 1,
            "target": {"endpoint": "opc.tcp://controller.example:40451"},
            "workflow_execution": {"allow_discovered_processes": True},
            "cu_execution": {
                "state_changing_methods": {
                    "allowed_methods": ["SelectJoiningProcess", "DeselectJoiningProcess"],
                },
            },
        }
    )
    trig = StartSelectedJoiningResultTrigger(MagicMock(), MagicMock(), 2, profile)
    trig._resolve_ijt_namespace_index = AsyncMock(return_value=2)
    trig._get_joining_process_management = AsyncMock(return_value=MagicMock())
    trig._resolve_tool_piu = AsyncMock(return_value="urn:tool:1")

    prog1 = SimpleNamespace(
        JoiningProcessMetaData=SimpleNamespace(Classification=2),
        JoiningProcessIdentification=SimpleNamespace(JoiningProcessId="prog-1"),
        JoiningProcessIdentificationOrigin=SimpleNamespace(JoiningProcessOriginId="1"),
    )
    prog2 = SimpleNamespace(
        JoiningProcessMetaData=SimpleNamespace(Classification=2),
        JoiningProcessIdentification=SimpleNamespace(JoiningProcessId="prog-2"),
        JoiningProcessIdentificationOrigin=SimpleNamespace(JoiningProcessOriginId="2"),
    )
    trig._get_joining_process_list = AsyncMock(return_value=[prog1, prog2])
    trig._select_joining_process = AsyncMock(return_value=True)

    active_output = [SimpleNamespace(JoiningProcessId="prog-1"), 0, "OK"]
    with patch(
        "helpers.method_caller.find_and_call_method",
        AsyncMock(return_value=MethodCallResult(success=True, output=active_output, service_good_confirmed=True)),
    ):
        outcome = await trig.trigger_select_process_event()

    assert outcome.triggered is True
    assert outcome.joining_process_id == "prog-2"
    assert outcome.joining_process_origin_id == "2"
    assert outcome.expected_event_entity_ids == ("prog-2", "2")


@pytest.mark.asyncio
async def test_start_selected_joining_spec_test_accepts_target_server_trigger_outcome():
    """test_start_selected_joining_triggers_result_ready_event accepts TargetServerTriggerOutcome."""
    from specification_tests.test_joining_process import test_start_selected_joining_triggers_result_ready_event

    fake_trigger = SimpleNamespace(
        is_simulator=False,
        trigger_single=AsyncMock(
            return_value=TargetServerTriggerOutcome(
                triggered=True,
                method="StartSelectedJoining",
                results_confirmed=1,
            )
        ),
    )
    await test_start_selected_joining_triggers_result_ready_event(
        subscription_client=MagicMock(),
        opcua_client=MagicMock(),
        ns_indices={},
        result_trigger=fake_trigger,
    )
    fake_trigger.trigger_single.assert_awaited_once()


@pytest.mark.asyncio
async def test_collect_any_joining_system_event_with_elapsed_measures_winning_candidate_only():
    """Timing helper resets t_attempt per candidate so slow skipped candidates do not inflate latency."""
    from specification_tests.test_events import _collect_any_joining_system_event_with_elapsed

    fake_event = SimpleNamespace(EventContent=SimpleNamespace(AssociatedEntities=[]))
    fake_collector = MagicMock()
    fake_collector.__aenter__ = AsyncMock(return_value=fake_collector)
    fake_collector.__aexit__ = AsyncMock(return_value=None)
    fake_collector.subscribe = AsyncMock(return_value=None)
    fake_collector.collect = AsyncMock(return_value=[fake_event])

    fake_trigger = SimpleNamespace(
        is_simulator=False,
        trigger_event=AsyncMock(
            side_effect=[
                TargetServerTriggerOutcome(triggered=False, skip_reason="candidate 1 skipped"),
                TargetServerTriggerOutcome(triggered=True),
            ]
        ),
    )
    fake_sub_client = MagicMock()

    monotonic_values = iter([100.0, 140.5, 140.7])
    with (
        patch("specification_tests.test_events.EventCollector", return_value=fake_collector),
        patch("specification_tests.test_events.time.monotonic", side_effect=lambda: next(monotonic_values)),
    ):
        events, elapsed = await _collect_any_joining_system_event_with_elapsed(
            fake_sub_client,
            fake_trigger,
            ns_ijt=2,
            timeout_s=30.0,
        )

    assert events == [fake_event]
    assert elapsed == pytest.approx(0.2)
