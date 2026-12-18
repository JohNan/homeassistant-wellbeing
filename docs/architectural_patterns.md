# Architectural Patterns

## 1. Dynamic Entity Mapping
Instead of hardcoding entities, platforms query the coordinator's parsed capability models to instantiate entities dynamically.
- Setup helper: [binary_sensor.py:L10-25](file:///workspace/homeassistant-wellbeing/custom_components/wellbeing/binary_sensor.py#L10-25)
- Entity representation in api model: [api.py:L130-161](file:///workspace/homeassistant-wellbeing/custom_components/wellbeing/api.py#L130-161)

## 2. Hybrid Polling and SSE Livestream Coordinator
Integrates a `pyelectroluxgroup` 0.3.0 direct-`aiohttp` SSE livestream loop (with livestream URL caching and status-aware progressive backoff) alongside a polling coordinator. The coordinator starts at the configured `base_interval` and dynamically adjusts its polling interval via `set_stream_active`: extending to `base_interval * 5` while the livestream is connected and falling back to `base_interval` (rescheduling any pending refresh timer when shortened) whenever the stream disconnects or exits. To prevent frequent stream updates from delaying/postponing polling updates (which fetch poll-only metadata like map coordinates), stream updates notify listeners via `async_update_listeners()` without resetting the coordinator's next poll timer.
- Live stream listening task: [__init__.py:L87-90](file:///workspace/homeassistant-wellbeing/custom_components/wellbeing/__init__.py#L87-90)
- Dynamic polling interval adjustment (`set_stream_active`): [__init__.py:L174-198](file:///workspace/homeassistant-wellbeing/custom_components/wellbeing/__init__.py#L174-198)
- Stream event dispatch and fallback guard (`_listen_for_changes`): [__init__.py:L225-251](file:///workspace/homeassistant-wellbeing/custom_components/wellbeing/__init__.py#L225-251)

## 3. CPU-Bound Map Rendering in Executors
Transforms local coordinates (crumbs, vacuum poses) into a PNG map. Map computation and image drawing (via Pillow) are synchronous and CPU-bound, requiring offloading to an executor thread to keep the event loop non-blocking.
- Map renderer entry point: [map_renderer.py:L20-22](file:///workspace/homeassistant-wellbeing/custom_components/wellbeing/map_renderer.py#L20-22)
- Camera execution wrapper: [camera.py:L138-164](file:///workspace/homeassistant-wellbeing/custom_components/wellbeing/camera.py#L138-164)

## 4. Automatic Token Renewal Persistence
Integrates the `pyelectroluxgroup` token manager into Home Assistant's config entries. Once refreshed, updated keys are written back into the entry options to prevent stale authentication keys upon restart.
- Token manager implementation: [__init__.py:L189-212](file:///workspace/homeassistant-wellbeing/custom_components/wellbeing/__init__.py#L189-212)
