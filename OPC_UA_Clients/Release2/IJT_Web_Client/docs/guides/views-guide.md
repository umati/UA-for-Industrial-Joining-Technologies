# Views Guide

This guide covers the UI in [`src/javascripts/views`](../../src/javascripts/views).

## Purpose

The `views` folder contains UI screens and UI helpers that:
- render data from `ijt-support` managers/models,
- trigger connection/read/browse/method actions,
- visualize results/traces/envelope checks.

## Core Pattern

Most screens extend [`BasicScreen`](../../src/javascripts/views/graphic-support/basic-screen.mjs)
directly or through a subclass.

Typical lifecycle:
1. `constructor(...)` builds static DOM containers and stores manager references.
2. `activate()` builds/initializes interactive UI areas.
3. `initiate()` runs each time tab/screen is opened.
4. event handlers update UI and call manager methods.

Tabs are managed by [`TabGenerator`](../../src/javascripts/views/graphic-support/tab-generator.mjs).

## Main View Groups

- `servers/`:
  endpoint list and connect/disconnect flow.
- `tab-setup/`:
  endpoint-specific tab composition and compact endpoint readiness diagnostics.
- `address-space/`:
  browse/read visualization of the address space
- `methods/`:
  method invocation UI.
- `trace/`:
  chart rendering, zoom, and interaction.
- `envelope/`:
  limit/selection configuration and validation overlays.
- `standard-demo/`:
  demo screens for joint/program/result usage.
- `Demos` tab composition:
  demo-related screens are grouped under the `Demos` parent tab via `tab-setup/demo-tabs.mjs`.
- `complex-result/`:
  hierarchical/enveloped result rendering of batches and jobs.
- `assets/`, `entities/`, `joints/`:
  domain-focused editing and visualization screens.
- `graphic-support/`:
  reusable UI primitives (tabs, basic controls, settings).

## Endpoint Readiness UX

Endpoint screens expose the user-facing state near the endpoint URL, not as a
dedicated full-page Connection tab. The readiness pill is the primary signal:

- `Ready`: OPC UA connection established, subscription active, and IJT
  Tightening System discovered.
- `Connecting`: endpoint connection/setup is still in progress.
- `Limited`: OPC UA connected but subscription or IJT model discovery is not
  complete.
- `Disconnected`: endpoint is not connected or is closing.

Keep detailed Connection, Subscription, and IJT Tightening System checks inside
the expandable diagnostics panel. The panel title must stay visually distinct
from the diagnostic rows so it does not read like a fourth status check. Do not
reintroduce a full endpoint Connection tab just to display those three
diagnostic labels.

## Styling Rules (current project)

- Use CSS classes in `nodeStyle.css` for static styling.
- Keep inline style only for truly dynamic positioning/sizing (e.g., drag overlay pixel positions).
- Reuse existing utility/layout classes when possible.

## Safe Edit Rules

- Do not break `BasicScreen` API expectations (`activate`, `initiate`, `close` patterns).
- Keep tab selection behavior compatible with `TabGenerator`.
- Preserve manager callback wiring (`subscribe(...)`) and event propagation.
- Prefer minimal view-local changes; avoid moving protocol/model logic into views.

## Common Agent Tasks

- Move static inline styles to CSS classes.
- Fix UI rendering issues without changing data contracts.
- Improve layout readability and consistency.
- Add small UX safeguards (empty-state checks, null guards).

## Validation Checklist

After view edits:
- `npm run lint` passes.
- App opens at `http://localhost:3000`.
- WebSocket backend is reachable.
- Key screens still open and render:
  - Servers
  - Endpoint tabs
  - Trace/Envelope
  - Demo screens

## Related Docs

- [IJT support guide](ijt-support-guide.md)
- [Models guide](models-guide.md)
- [Result model guide](result-model-guide.md)
