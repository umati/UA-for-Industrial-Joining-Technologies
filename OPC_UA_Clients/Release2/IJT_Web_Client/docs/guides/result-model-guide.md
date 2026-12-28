# Result Model Guide

This guide covers the models in
[`src/javascripts/ijt-support/models/results`](../../src/javascripts/ijt-support/models/results).

## Goal

The result model turns OPC UA result payloads into a predictable object graph used by:
- result rendering UI,
- trace visualization,
- envelope limit checks (`src/javascripts/views/envelope`),
- result hierarchy (job -> batch -> tightening).

## Main Classes

- `result-data-type.mjs` (`ResultDataType`):
  base model for all results.
- `tightening-data-type.mjs` (`TighteningDataType`):
  specialization for single tightening results (classification `1`).
- `batch-data-type.mjs` (`BatchDataModel`):
  specialization for batch results (classification `3`).
- `job-data-model.mjs` (`JobDataModel`):
  specialization for job results (classification `4`).
- `joining-result-data-type.mjs`:
  model for items inside `ResultContent`.
- `step-result-data-type.mjs`:
  model for step-level result values.
- `result-meta-data.mjs`:
  metadata model (ID, classification, timing, etc.).
- `result-counters.mjs`:
  counters in metadata.
- `result-value-data-type.mjs`:
  individual result value entries.
- `tightening-trace-data-type.mjs` (also contains step/trace content types):
  trace model used for graphing and envelope logic.

## Type Routing (important)

For a result matched by the cast map with `ResultMetaData.CreationTime`,
[`ModelManager.factory()`](../../src/javascripts/ijt-support/models/model-manager.mjs)
chooses the concrete class by `ResultMetaData.Classification`:
- `1` -> `TighteningDataType`
- `3` -> `BatchDataModel`
- `4` -> `JobDataModel`
- other -> `ResultDataType`

Results without a creation time use the cast-map constructor rather than this
classification switch. A `ResultDataType` with no creation time reports `isReference`.

## Result Event Sources

The Events page preserves the source of each result while using the same result payload model:

- `ResultEvent` is a live result notification.
- `RequestedResultEvent` is a stored result returned after `RequestResults` or
  `RequestUnacknowledgedResults`.

`RequestedResultEventType` (IJT Base NodeId `1035`) is routed through
`JoiningSystemResultReadyEventModel`, because its `Result` payload has the
same shape as a live joining-system result.

## Common Result Shape

After parsing, a result object usually looks like:

```text
ResultDataType / TighteningDataType / BatchDataModel / JobDataModel
  ResultMetaData (ResultMetaData)
    ResultId
    Name
    Classification
    ResultEvaluation
    CreationTime
    ProcessingTimes
    ResultCounters (ResultCounters[])
    AssociatedEntities (EntityDataType[])
  ResultContent (JoiningResultDataType[])
    StepResults (StepResultDataType[])
      StepResultValues (ResultValueDataType[])
    Trace (TighteningTraceDataType)
      StepTraces (StepTraceDataType[])
        StepTraceContent (TraceContentDataType[])
```

## Key Helper Properties (ResultDataType)

The base class exposes convenience getters used widely by UI:
- `id` -> `ResultMetaData.ResultId`
- `name` -> `ResultMetaData.Name`
- `classification` -> `ResultMetaData.Classification`
- `isPartial` -> `ResultMetaData.IsPartial === 'True'`
- `evaluation` -> `true` for `ResultEvaluationEnum.OK` or numeric `1`
- `time` -> end time from processing times (or fallback text)
- `isReference` -> true when metadata has no `CreationTime`

It also initializes:
- `ClientData.rebuildState` (claimed/resolved/partial flags),
which other modules rely on for rebuild/merge behavior.

## Tightening-Specific Behavior

`TighteningDataType` adds trace/result helpers:
- `getStep(stepId)` to fetch a matching step from `ResultContent`.
- `simplifyAllTracePoints()` to flatten all step traces into arrays per dimension (plus `"TIME TRACE"`).
- `simplifiedTraceToStepAndIndex(idx)` to map flattened index back to source step/index.

If trace exists, it links step trace IDs and step result IDs using linked-value objects.

## Linked-Value Contract

`TighteningTraceDataType.createConnections()` rewrites references like:

```js
{
  type: 'linkedValue',
  value: '<original id>',
  link: <object reference>
}
```

Keep this shape unchanged. UI code expects `type`, `value`, and `link`.

## How UI Uses the Model

Typical usage pattern:
1. Receive parsed result from manager.
2. Read metadata via getters (`id`, `name`, `classification`, `evaluation`).
3. For tightening results:
   - use `ResultContent[0].Trace` for plotting,
   - use `StepResults` and tagged values for details,
   - use flattening helpers for envelope checks.
4. For job/batch:
   - treat as hierarchical containers in consolidated result views.

## Practical Example (safe checks)

When handling a result:

```js
if (typeof result.simplifyAllTracePoints === 'function' && result.ResultContent?.[0]?.Trace) {
  const points = result.simplifyAllTracePoints()
  // use points['angle'], points['torque'], points['TIME TRACE']
}
```

## Safe Change Rules

- Do not remove or rename convenience getters in `ResultDataType`.
- Do not remove `ClientData.rebuildState` initialization.
- Preserve cast mappings in constructors.
- Preserve linked-value object format in trace-step linking.
- Keep `parameters.Value` unwrapping logic where present.

## When Adding New Result Fields

1. Add cast mapping in relevant class constructor.
2. Keep incoming key casing aligned with payload.
3. Add helper getter only if consumed in multiple places.
4. Verify:
   - lint passes,
   - tightening trace still renders,
   - job/batch hierarchy still displays.
