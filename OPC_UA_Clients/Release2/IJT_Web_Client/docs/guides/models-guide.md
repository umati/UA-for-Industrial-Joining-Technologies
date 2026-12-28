# Models Guide

This guide covers the model layer in
[`src/javascripts/ijt-support/models`](../../src/javascripts/ijt-support/models).

## Purpose

The model layer converts OPC UA payloads (events, reads, result content) into structured JS classes.
Core goals:
- normalize mixed payload shapes (`Value`, `ExtensionObject`, flattened event fields),
- cast nested objects into typed models,
- connect results/entities/joints to managers and UI code.

## Main Files

- [`model-manager.mjs`](../../src/javascripts/ijt-support/models/model-manager.mjs): central factory and top-level routing.
- [`ijt-base-model.mjs`](../../src/javascripts/ijt-support/models/ijt-base-model.mjs): recursive object/array casting engine.
- `default-node.mjs`: model for browsed address-space nodes.
- `support-models.mjs`: helper models (`LocalizationModel`, `NodeId`, etc.).

Domain folders:
- `results/`: tightening/job/batch/result models and trace models.
- `events/`: event models (joining system events, result-ready events).
- `entities/`: entity model and `EntityTypes`.
- `joints/`: joint model.

## Construction Flow

1. Raw payload enters via `ModelManager`:
- `createModelFromEvent(msg)`
- `createModelFromRead(values)`
- `createModelFromNode(node)`

2. `ModelManager.factory(parameterName, content, castMapping)` decides class:
- uses explicit `castMapping` first, matching keys case-insensitively,
- then falls back to simple type handlers (`LocalizationModel`, `NodeId`),
- else creates `IJTBaseModel`.

3. `IJTBaseModel` recursively walks properties:
- arrays -> maps each element through factory,
- objects -> factory,
- primitives -> direct assignment,
- ignores `pythonclass`.

## Result Model Routing

`ModelManager.factory` routes matching result payloads with a creation time by
classification and emits `resultTypeNotification(result)`. See [result routing](result-model-guide.md#type-routing-important)
for the class mapping and how references differ.

## Important Side Effects

Some model constructors update managers:
- `entities/entity-data-type.mjs` -> `modelManager.entityManager.addEntity(this)`
- `joints/joint-data-type.mjs` -> `modelManager.jointManager.addEntity(this)`

Do not remove these unless you also refactor all manager/UI consumers.

## Case/Key Mapping Notes

Payload keys are mixed case and sometimes transformed.
Examples:
- `JoiningResultDataType` cast map uses lower-case keys (`stepResults`, `resultMetaData`, `trace`) that map incoming structures into PascalCase properties after model construction.
- Event models in `events/` clean flattened names like `JoiningSystemEventContent/...` and `Result/...`.

When adding new mappings, match the incoming key names exactly as seen in payloads.

## References and Linking

`results/tightening-trace-data-type.mjs` links step results and traces in both
directions. Preserve the [linked-value contract](result-model-guide.md#linked-value-contract).

## Safe Change Checklist For Agents

Before edits:
- identify whether change impacts parsing, casting, side effects, or UI assumptions.

During edits:
- keep constructor signatures stable,
- keep cast mappings explicit,
- avoid removing manager side effects,
- preserve `ClientData.rebuildState` usage in result models.

After edits:
- run `npm run lint`,
- smoke test app startup (`npm run start` + backend),
- verify one event/result path still renders in UI.

## Common Tasks

Add a new nested model type:
1. create class file under the correct domain folder,
2. add cast mapping in parent model constructor,
3. ensure `ModelManager.factory` can resolve class name (string in mapping),
4. verify payload key casing.

Add a new event field mapping:
1. update the cleaner function in `events/`,
2. add cast mapping where needed,
3. verify both event text and result-ready flows still parse.

## Anti-Patterns

- Using ad-hoc parsing outside `ModelManager`/`IJTBaseModel`.
- Mutating payload shape in unrelated UI code.
- Replacing linked-value objects with raw IDs.
- Removing fallback behavior for unknown classifications/types.
