# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this
repository.

## Project Overview

A modern, type-safe, async Python library for controlling LIFX smart devices over the local network.
Built with Python's built-in `asyncio` for async/await patterns and features auto-generated protocol
structures from a YAML specification. Published on PyPI as `lifx-async` (`pip install lifx-async`).

**Python Versions**: 3.11, 3.12, 3.13, 3.14 (tested on all versions via CI). CI also runs 3.15
as a non-blocking cell (`continue-on-error`) ahead of declaring support
**Runtime Dependencies**: Zero - completely dependency-free!
**Async Framework**: Python's built-in `asyncio` (no external async library required)
**Test Isolation**: lifx-emulator-core runs embedded in-process for fast, cross-platform testing

## Privacy and Hardware Identifiers

- Never commit personally identifiable information or live infrastructure identifiers. This
  includes real device serials or MAC addresses, IP addresses, local hostnames, account names and
  raw hardware-discovery output.
- Committed evidence must replace every live serial and address with a stable, format-preserving
  pseudonym from the operator's private mapping. Keep that mapping outside this repository; never
  copy it into source, planning artefacts, logs, prompts, reports or agent memory.
- When a check must establish that evidence came from an approved physical device, validate the raw
  result locally against the external mapping first. Commit only the pseudonymised artefact and
  retain the identity assertion as operator-controlled evidence outside the repository.
- Raw probe output may exist transiently in the local terminal or an ignored temporary file, but it
  must be sanitised before being copied into any tracked file. Hardware probes and diagnostic
  scripts may emit live identifiers, so treat their output as private by default.
- Tests and documentation must use clearly synthetic identifiers and non-live example addresses.
  Preserve stable aliases across related artefacts so evidence remains correlatable without
  revealing the underlying device or network.
- Before staging hardware or network evidence, inspect the staged diff for serials, MAC addresses,
  IP addresses, hostnames and other PII. If a raw identifier reaches a local commit, amend or rewrite
  it before any push; a later redaction commit is insufficient because the identifier remains in
  history.

## Measured Tree

- Coverage measures the shipped library, `src/lifx`, plus any code a CI job executes to produce or
  validate a shipped artefact. Today that second category is exactly one file,
  `scripts/generate_theme_data.py`.
- Operator and maintainer tooling is never measured, even when a CI job runs it. The maintainer
  tooling under `.github/` sits outside the measured tree regardless of its own test coverage.
- The rule yields exactly two coverage targets, `--cov=lifx` and `--cov=generate_theme_data`.
  A change to that list is a change to the rule.

## Git Commits

- Use Conventional Commit messages.
- Do not use GSD phase or plan metadata as a Conventional Commit scope. Scopes such as `10`,
  `phase-10` and `10-07` describe planning bookkeeping rather than a repository component. Omit the
  scope when no stable repository-specific scope applies.
- Always use `git commit -S -s` so every commit is GPG-signed and carries the developer sign-off.

## Essential Commands

### Development Setup

```bash
# Sync all dependencies (including dev)
uv sync

# Install only the core library (zero dependencies)
uv sync --no-dev
```

### Adding a dependency

```bash
# Add a runtime dependency (use sparingly - library is currently dependency-free!)
uv add some-package

# Add a development dependency
uv add --dev pytest-cov
```

### Testing

```bash
# Run all tests
uv run --frozen pytest

# Run specific test file
uv run pytest tests/test_devices/test_light.py -v

# Run with coverage
uv run pytest --cov=lifx --cov-report=html

# Verbose output
uv run --frozen pytest -v

# Run with emulator integration tests (lifx-emulator-core is a required dev dependency)
# Use --disable-emulator to skip the normal embedded-emulator suite explicitly
uv run pytest
```

Pytest retries each test once, with no delay, only when it raises the exact
`LifxTimeoutError`, `LifxConnectionError`, or `LifxNetworkError` type. Assertion
failures and all other exceptions fail immediately. The suite-wide 60-second
timeout covers two complete default 16-second request attempts; emulator tests
receive a 120-second timeout. The targeted IPv6 emulator lookup retains two
retries with a one-second delay on Windows because its socket and scheduler
window can outlast one immediate retry. That targeted override also admits the
assertion-shaped no-response result. It is applied during collection only on
Windows; elsewhere the test keeps the global one immediate network retry and
ordinary assertion failures still fail immediately.

Two opt-in categories, `tooling` (the CI tooling tests under `tests/test_ci/`) and `benchmark`
(performance baselines), are deselected from the default run and re-admitted by their own flag:

```bash
# Run the whole suite plus the tooling tests
uv run --frozen pytest --tooling

# Run the tooling tests alone
uv run --frozen pytest --tooling tests/test_ci

# Run the whole suite plus the benchmark tests
uv run --frozen pytest --benchmark
```

The product-update workflow runs `--tooling` only for its monitor regression test;
the main CI suite runs neither flag. Both categories can also be run by hand.
A default run still imports the tooling test
modules before deselecting them, because `pytest_collection_modifyitems` runs after collection has
already imported them: a tooling test that fails at import breaks the default run, and the
deselected count reported in the summary is what makes the exclusion visible rather than silent.

`tests/test_ci/conftest.py` inserts `.github` into `sys.path` so the tooling tests can import
`check_patch_coverage` and `patch_coverage_guard` flatly. It is not an initial-argument conftest,
so the insert only happens when that directory is collected.

The request and discovery observation seams in `lifx.network.connection` and
`lifx.network.discovery.udp` are private task-attribute hooks used only by tests. The sinks that
attach to them live in `tests/conftest.py`.

### Code Quality

```bash
# Format code
uv run ruff format .

# Lint with auto-fix
uv run ruff check . --fix

# Type check (Pyright, standard mode)
uv run pyright
```

### Protocol Update

```bash
# Source: https://github.com/LIFX/public-protocol/blob/main/protocol.yml
# Regenerate Python protocol code
uv run python -m lifx.protocol.generator
```

### Products Registry Update

```bash
# Source: https://github.com/LIFX/products/blob/master/products.json
# Regenerate Python product registry
uv run python -m lifx.products.generator
```

### Documentation

```bash
# Serve documentation locally with hot reload
uv run zensical serve

# Build static documentation
uv run zensical build
uv run llmstxt-standalone build

# Deploy to GitHub Pages via the Documentation workflow
gh workflow run docs.yml
```

## Architecture

### Layered Architecture (Bottom-Up)

1. **Protocol Layer** (`src/lifx/protocol/`)

   - Auto-generated from `protocol.yml` using `generator.py`
   - `protocol_types.py`: Enums and field structures (HSBK, TileStateDevice, etc.)
   - `packets.py`: Packet classes with PKT_TYPE constants
   - `header.py`: LIFX protocol header (36 bytes)
   - `serializer.py`: Binary serialization/deserialization
   - `models.py`: Protocol data models (`Serial` dataclass, HEV types)
   - `base.py`: Base classes for protocol structures
   - **Focus on lighting**: Button and Relay items are automatically filtered during generation (not
     relevant for light control)
   - **Never edit generated files manually** - download updated `protocol.yml` from LIFX official
     repo instead

2. **Network Layer** (`src/lifx/network/`)

   - `transport.py`: UDP transport using asyncio
   - `discovery/`: Canonical discovery implementation package
     - `__init__.py`: Compatibility umbrella for documented low-level UDP imports
     - `udp.py`: UDP discovery with `DiscoveredDevice` and `DiscoveryResponse`
     - `coordinator.py`: Process-wide active UDP sweep coordination
     - `mdns/`: mDNS/DNS-SD implementation (zero-dependency, stdlib only)
       - `discovery.py`: Per-call service-record assembly and supported device construction.
         Each sweep sends an initial DNS-SD PTR service query, may retransmit that PTR query
         once at one second and once at three seconds within the caller's deadline, and
         assembles valid legacy-unicast replies during the quiet window. When a valid SRV
         target still lacks a usable address, it conditionally sends bounded A/AAAA follow-ups:
         one successful send, or no more than two failed attempts, for each of at most 64
         targets
       - `dns.py`: DNS wire format parser for PTR, SRV, A, TXT records
       - `transport.py`: `MdnsTransport` sends IPv4 multicast queries from an ephemeral port and
         receives only direct legacy-unicast replies; it does not join the multicast group or
         receive unsolicited announcements
       - `types.py`: Internal service-record model; record cache state belongs to one discovery
         call and is never reused
   - `connection.py`: Device connection with retry logic and lazy opening
   - `device_gate.py`: Process-wide per-device request gate for serialized devices (host firmware
     major version 1, or not yet known): one request at a time with `SERIALIZED_REQUEST_GAP`
     after each, shared by every connection to the device (`.claude/adr/0003-serialized-devices.md`)
   - `message.py`: Message building and parsing with `MessageBuilder`
   - `mdns/`: Thin compatibility re-exports for the former mDNS import paths
   - Lazy connection opening (auto-opens on first request)

3. **Device Layer** (`src/lifx/devices/`)

   - `base.py`: Base `Device` class with common operations: `from_ip()`, label, power, version, info
   - `light.py`: `Light` class (color control, waveforms: pulse, breathe)
   - `hev.py`: `HevLight` class (Light with HEV anti-bacterial cleaning cycle control)
   - `infrared.py`: `InfraredLight` class (Light with infrared LED control for night vision)
   - `multizone.py`: `MultiZoneLight` for strips/beams (zone-based color control)
   - `matrix.py`: `MatrixLight` for matrix devices (2D pixel control: tiles, candle, path)
   - `ceiling.py`: `CeilingLight` class (extends `MatrixLight` with independent uplight/downlight component control for LIFX Ceiling products)
   - `mirror.py`: `MirrorLight` class (extends `MatrixLight` with independent front/back component control for LIFX Mirror products; both components are multi-zone rings)
   - `component/light.py`: `ComponentMatrixLight`, the shared base of `CeilingLight` and `MirrorLight`. Both components share one tile, and the firmware runs one transition per tile, reports in-flight colors from Get64 and reports the old power level until a power-off fade finishes, so it remembers the tile and power it last wrote until the device catches up (`Pending`)
   - `component/state.py`: Shared helpers for component-based devices (color comparison, serialization, atomic state-file I/O, `Pending`) and the firmware-effect palette rule shared by Morph and Move: `derive_effect_palette()` for a single color, `sample_effect_palette()` for Morph's palette from a device showing several colors, and `validate_effect_palette()` for the shared size check
   - State caching with configurable TTL to reduce network traffic

4. **High-Level API** (`src/lifx/api.py`)

   - `discover()`: Async generator yielding devices via UDP broadcast
   - `discover_mdns()`: Explicit alternative to broadcast discovery that yields devices
     incrementally as an async generator. It uses the bounded initial-PTR, retransmission,
     and conditional address-follow-up model described above, and may be unavailable on
     networks or devices that do not expose the required DNS-SD service records; callers can
     fall back to `discover()`
   - `find_by_serial()`: Find specific device by serial number
   - `find_by_label()`: Async generator yielding devices matching label (exact or substring)
   - `find_by_ip()`: Find a device by IPv4 or IPv6 literal using a targeted UDP discovery request; link-local IPv6 requires a zone ID
   - `DeviceGroup`: Batch operations (set_power, set_color, etc.)
   - `LocationGrouping` / `GroupGrouping`: Organizational structures for location/group-based grouping

5. **Animation Layer** (`src/lifx/animation/`)

   - `animator.py`: High-level `Animator` class with direct UDP sending
   - `flow.py`: Ack-gated flow control
   - `framebuffer.py`: Multi-tile canvas mapping and orientation correction
   - `packets.py`: Prebaked packet templates (`MatrixPacketGenerator`, `MultiZonePacketGenerator`)
   - `orientation.py`: Tile orientation remapping with LRU-cached lookup tables
   - Optimized for high-frequency frame delivery (up to ~20 FPS) for real-time effects
   - Uses protocol-ready uint16 HSBK values (no conversion overhead)
   - Multi-tile canvas support using `user_x`/`user_y` tile positions

6. **Effects Layer** (`src/lifx/effects/`)

   - 27 software effects (aurora, flicker, plasma, rainbow, twinkle, etc.)
   - `base.py`: Base effect class with frame generation interface
   - `registry.py`: Effect registry for discovering available effects by name
   - `state_manager.py`: Effect state management for running effects on devices
   - `level.py`: `Level`, a participant's brightness level and its fade. The frame loop scales every frame by it after clamping; `EffectColorloop` scales each step write by the level due when the write ends. `ShownLevel` is the level the light itself shows, which trails `Level` until the next frame or write lands. `prestate_at()` in `state_manager.py` scales what is restored
   - `models.py`: Shared effect models and configuration types
   - Effects generate HSBK frames consumed by the Animation Layer

7. **Theme Layer** (`src/lifx/theme/`)

   - `theme.py`: Theme definitions (named color palettes)
   - `library.py`: Built-in theme library
   - `generators/theme.py`: Gradient generators for `apply_theme()`
   - `generators/mood.py`: `MoodGenerator`, the LIFX app's mood recipes for `apply_mood()` and `animate_mood()`
   - `generators/canvas.py`: Internal `Canvas` rendering primitive

8. **Onboarding Layer** (`src/lifx/onboard/`)

   - Imported explicitly as `lifx.onboard`; nothing is exported from the top-level `lifx` namespace.
     Standard library only
   - `machine.py`: `onboard()`, the seven-phase SoftAP sequence (scan, join, wait, dial, configure,
     rejoin, verify) with host recovery, and the timing defaults (`FIND_TIMEOUT` ... `VERIFY_POLL`)
   - `bulk.py`: `bulk_onboard()`, the same sequence in a loop with verification interleaved through
     one `DeviceWatcher`
   - `softap.py`: `SoftApClient` Protocol, `SoftApConnection` (TLS client for `172.16.0.1:56700`,
     certificate verification off, optional `legacy_tls`) and `build_access_point_message()`
   - `protocols.py`: `Scanner`, `Joiner` and the optional `CurrentNetworkReporter`,
     `NetworkForgetter` and `Disassociator`. lifx-async ships no implementation: host WiFi backends
     and the CLI live out of tree (`.claude/adr/0002-onboarding-seam.md`)
   - `models.py`, `events.py`, `result.py`, `errors.py`, `serials.py`, `verify.py`: `HomeNetwork`
     and `SoftApNetwork`, events and the drop-oldest `OnboardEventQueue`, `Result`, the
     `LifxOnboardError` hierarchy and `OnboardPhase`, serial and SoftAP-name helpers, and LAN
     verification
   - The password lives only in `HomeNetwork`; it never reaches a log, event, exception message or
     `repr`. Library errors repeat only the type name of a caller-supplied backend's exception

9. **Utilities**

   - `color.py`: `HSBK` class with RGB conversion, `Colors` presets
   - `const.py`: Critical constants (network settings, UUIDs, official URLs)
   - `exceptions.py`: Exception hierarchy (see Exception Hierarchy section below)
   - `products/`: Product registry module
     - `products/__init__.py`: Public API exports
     - `products/registry.py`: Auto-generated product database (from products.json)
     - `products/hidden_cells.py`: Hand-maintained cells with no LED per Candle, Ceiling and Luna family (`ProductInfo.hidden_zones`); each family's `verified` field records the date the maintainer verified it on hardware, or "pending" until then
     - `products/generator.py`: Generator to download and parse products.json

### Device Capabilities Matrix

Different LIFX device types support different features:

| Device Type | Color | Multizone | Matrix | Infrared | HEV | Variable Temperature | Components |
|-------------|-------|-----------|--------|----------|-----|----------------------|------------|
| Device      | ❌    | ❌        | ❌     | ❌       | ❌  | ❌                   | ❌         |
| Light       | ✅    | ❌        | ❌     | ❌       | ❌  | ✅                   | ❌         |
| InfraredLight | ✅  | ❌        | ❌     | ✅       | ❌  | ✅                   | ❌         |
| HevLight    | ✅    | ❌        | ❌     | ❌       | ✅  | ✅                   | ❌         |
| MultiZoneLight | ✅ | ✅        | ❌     | ❌       | ❌  | ✅                   | ❌         |
| MatrixLight | ✅    | ❌        | ✅     | ❌       | ❌  | ✅                   | ❌         |
| CeilingLight | ✅   | ❌        | ✅     | ❌       | ❌  | ✅                   | uplight/downlight |
| MirrorLight | ✅    | ❌        | ✅     | ❌       | ❌  | ✅                   | front/back |

**Device Detection**: The `products` registry automatically detects device capabilities based on
product ID and instantiates the appropriate device class.

### Exception Hierarchy

All exceptions inherit from `LifxError` (`src/lifx/exceptions.py`): `LifxDeviceNotFoundError`, `LifxTimeoutError`, `LifxProtocolError`, `LifxConnectionError`, `LifxNetworkError`, `LifxUnsupportedCommandError`, and `LifxOnboardError` with its phase-typed subclasses in
`src/lifx/onboard/errors.py` (`SoftApNotFoundError`, `SoftApJoinError`, `SoftApWaitTimeoutError`,
`HostLeftSoftApError`, `SoftApUnreachableError`, `SoftApDialError`, `SoftApSendError`,
`HostRejoinError`, `VerifyTimeoutError`, `InvalidSoftApTargetError`, `MissingCredentialsError`,
`LegacyTlsUnavailableError`).

### Key Design Patterns

- **Async Context Managers**: All devices and connections use `async with` for automatic cleanup
- **Type Safety**: Full type hints, validated with Pyright (standard mode)
- **Auto-Generation**: Protocol structures generated from YAML specification
- **State Caching**: Device properties cache values to reduce network requests
- **Lazy Connections**: Connections open automatically on first request
- **Async Generator Streaming**: Request/response communication via async generators

### State Caching

- Cached (semi-static): `label`, `version`, `host_firmware`, `wifi_firmware`, `location`, `group`, `hev_config`, `hev_result`, `zone_count`, `multizone_effect`, `tile_chain`, `tile_count`, `tile_effect`
- **Never cached** (volatile): `power`, `color`, `hev_cycle`, `zones`, `tile_colors`, `ambient_light_level` — always use `get_*()` methods
- **Derived, not cached** (computed on every read): `connectivity` is recomputed on every read from the device's own transport report in the most recent correlated response, and comes from discovery metadata until one has been observed. There is no cache entry to refresh or invalidate, but the two values it derives from are stored — the connection's observed transport report and the constructor's discovery metadata — so a new device-construction path must carry both across, which is what `adopt_cached_metadata()` exists to do
- **Current theme / current mood** (`MultiZoneLight` and `MatrixLight`): `current_theme` and `current_mood` read an in-memory `PaintRecord` (`devices/paint_record.py`), per device object, set for a slugged theme by `apply_theme()` / `apply_mood()` (painted zones or tiles), by `set_morph_effect()` and the `animate_mood()` Morph path (the palette actually sent, matched against `get_effect()`), and by the `animate_mood()` scroll (the software run, held while the effect runner reports it active). Every color or effect write ends it through `Light._zones_changed()`; `set_power()` keeps it. `get_current_theme()`, `get_current_mood()` and `refresh_state()` read the zones, tiles or effect and clear it on mismatch. A paint written with a fade (a mood fades in over `MOOD_FADE_SECONDS`) is still fading when its write returns and the light reports the in-flight colors until it ends, as firmware does, so the record carries `settles_at` and those readers, and the effect runner's prestate capture, wait for it first (`Light._await_paint_settled()`)
- **Component writes on Ceiling and Mirror**: only whole-light paints are tracked. Any write to one light component (colors, turning it on or off including the power-off the last lit component causes, or starting an effect on it) ends the record, including the `_write_tile()` branch that hands the tile to a running Animator. Whole-light `set_power()` keeps it
- `get_color()` returns `(color, power, label)` in a single request/response pair — most efficient way to get color + power
- No automatic expiration — application controls when to refresh

## Common Patterns

> **Full API docs, usage examples, and device-specific guides are available at
> https://djelibeybi.github.io/lifx-async/ and via context7 (`/djelibeybi/lifx-async`, 549 snippets).**
> The following covers only non-obvious gotchas not in the docs.

### Key Gotchas

- **Serial vs MAC**: Serial number usually matches MAC address. The one exception is firmware with `version_major == 3 and version_minor >= 70`, whose MAC is the serial with the final octet incremented (wrapping at 256). Both components are compared as integers: minor `9` is *below* minor `70`, so treating the version as a decimal misclassifies 3.9. Earlier 3.x builds (e.g. 3.50) match their serial. MAC calculation logic is in `devices/base.py` and the rule is pinned by `tests/test_devices/test_mac_address.py`.
- **HSBK dual formats**: User-facing `HSBK` uses float (hue 0-360, sat/bright 0.0-1.0, kelvin 1000-10000). Protocol/animation layer uses raw uint16 (0-65535 for H/S/B). Don't mix them.
- **`user_x`/`user_y` are not pixels**: A chain reports tile positions in tile-position units where 1.0 is always **8 pixels** — the width of the original Tile — regardless of the reporting tile's own size. Photons proves the constant twice: `rearrange.py` lays parts out with `user_x += part.width / 8`, and the arranger converts a dragged pixel back with `new_user_x / 8`. Scaling by the tile's own width instead is wrong for any mixed-geometry chain. `user_y` also grows **upwards** while canvas rows grow downwards, so it must be negated. One helper owns both rules — `lifx/geometry.py` (`TILE_POSITION_UNIT_PIXELS`, `tile_position_to_pixels()`, `tile_origin_pixels()`) — used by `MatrixLight.apply_theme()`, `MatrixGenerator.from_tiles()` and `FrameBuffer._for_multi_tile()`. It rounds where photons truncates, deliberately: the value only picks a canvas pixel and never goes on the wire. Halves round away from zero, not to even, so two tiles a pixel apart never collapse onto one origin. Tile *sizes* are equally not-8x8 — Candle is 5x6, Ceiling reports 16x8 — so `Canvas.add_points_for_tile()` and `Canvas.points_for_tile()` require explicit width/height and have no defaults. `Canvas` is an internal rendering primitive: it is importable but deliberately absent from `lifx.theme.__all__` and the published API docs, so its signatures can change without a major version.
- **Moods**: `apply_mood()` and `animate_mood()` reproduce the LIFX app's mood paint and Dynamic toggle. Two hand-maintained product sets in `lifx/products/quirks.py` steer them: `VERTICAL_THEME_PRODUCTS` (stripe moods paint along the long axis and a MOVE stripe mood scrolls down; every Candle, the Tube and the Mirror) and `MOVE_AS_MORPH_PRODUCTS` (Mirror, Spot and Path run firmware MORPH for MOVE moods). Neither is in `products.json`. Only a chain-capable product (the Tile) has its reported orientation applied; other matrix products' accelerometer readings are not used.
- **`get_color()` returns a triple**: `(color, power, label)` — most efficient single-request way to get color + power state
- **Ambient light sensor**: Returns 0.0 for both "no sensor" and "complete darkness". Light must be off for accurate readings.
- **High-frequency updates**: Use the Animation Layer (`src/lifx/animation/`) for performance-critical frame delivery rather than calling device methods directly.
- **Packet flow**: Create packet → `DeviceConnection.request()` → response auto-unpacked

### Concurrency Considerations

- Concurrent requests on a single connection are supported: a background receiver task routes each response to its request via per-request queues keyed by (source, sequence, serial), so responses never mix
- **Serialized devices** (`network/device_gate.py`, ADR 0003): a device whose host firmware major version is 1 reboots on overlapping requests, so `_transmit_and_listen()` holds a process-wide per-device gate from the first send until the request completes, with 20 ms after each. A device of unknown firmware is gated too, and `_initialize_state()` sends `GetHostFirmware` alone first (`_probe_host_firmware()`); a major-2-or-later reply releases every waiter at once. Queue time counts against the request timeout. Tests get a fresh registry per test (`_fresh_device_gates` in `tests/conftest.py`); a test that needs several requests in flight on one raw connection calls `allow_parallel_requests()`. The Animator refuses a known serialized light unless `enable_serialized=True`, and frame-streaming effects leave such lights out with a WARNING
- Different devices have different connections, so operations on multiple devices execute in parallel via `asyncio.gather()` (see `DeviceGroup` in `src/lifx/api.py`) or `asyncio.create_task()` for fire-and-forget fan-out. Internal concurrency uses these rather than `asyncio.TaskGroup`, so a batch operation raises its first failure rather than an `ExceptionGroup`, and `tests/test_api/test_api_batch_errors.py` pins that behaviour
- Request/response uses async generators: single-response requests break after first response, multi-response requests stream until timeout or early exit
- A connection keeps one random source for its whole life and numbers every message it sends, retransmits included, with the next sequence (uint8, wrapping, skipping any still awaited): `_allocate_message_id()`. Do not go back to a source per request: White 900 BR30 firmware 1.5 treats a new source as a new client and drops the replies it still owes the previous one. Only when all 256 sequences are awaited does the connection move to a new source.
- A reply only counts if its packet type can answer the request (`_reply_types()`: `STATE_TYPE`, `_other_reply_types` and `StateUnhandled` for a Get or Echo, `Acknowledgement` or `StateUnhandled` for a Set). Any other type is logged at DEBUG and passed over, because a late reply could match a different request once its sequence is reused. That can happen well before 256 messages when many sequences are awaited. A late reply of the right type is not detected
- **No rate limiting** built in — devices handle ~20 msg/sec; application developers should implement their own if needed

**Discovery DoS Protection:**

The `discover_devices()` function implements DoS protection through:
- **Source ID validation** - Rejects responses with mismatched source IDs
- **Serial validation** - Rejects invalid/broadcast serial numbers
- **Overall timeout** - Discovery stops after timeout seconds (default: 15.0)
- **Idle timeout** - Discovery stops when no responses are received for ~4 seconds (max_response_time × idle_timeout_multiplier). The window measures network silence, not wall time: it is reset again when the consumer resumes the generator, so time spent inside the `async for` body is excluded. The overall timeout bounds a slow consumer — and since one request's wall deadline (16 s) exceeds the default discovery window (15 s), an unreachable device can still end a default-timeout sweep via that overall deadline.

## Testing Strategy

- **2425+ tests total** (comprehensive coverage across all layers)
- **Protocol Layer**: 159 tests (serialization, header, packets, generator validation)
- **Network Layer**: 183 tests (transport, discovery, connection, message, mDNS, async generator requests)
- **Device Layer**: 375 tests (base, light, ceiling, hev, infrared, multizone, matrix, state management, MAC address)
- **API Layer**: 63 tests (discovery, batch operations, organization, themes, error handling)
- **Effects Layer**: 1249 tests (27 built-in effects, registry, state manager, integration, capability filtering)
- **Theme Layer**: 146 tests (themes, canvas, generators, library, apply_theme)
- **Animation Layer**: 123 tests (animator, framebuffer, packets, orientation)
- **Utilities**: 127 tests (color conversion, product registry, RGB roundtrip)

### Integration Tests with lifx-emulator-core

Some tests require `lifx-emulator-core` to run integration tests against real protocol implementations.
The emulator runs **embedded in-process** as a dev dependency, providing:
- Fast startup (~5-10ms vs 500ms+ for subprocess)
- Cross-platform support (Windows, macOS, Linux)
- Direct access to emulator internals for scenario testing

**Setup**: The emulator is automatically installed as a dev dependency:
```bash
uv sync  # Installs lifx-emulator-core automatically
```

**Running Integration Tests**:
- Tests marked with `@pytest.mark.emulator` use the embedded emulator
- The emulator is a required development dependency; pytest collection fails
  if it is unavailable
- **Works on all supported Python versions (3.11+)**

**External Emulator Management**:

For cases where you want to manage the emulator separately (or test against actual hardware):

```bash
# Use an externally managed emulator instance
LIFX_EMULATOR_EXTERNAL=1 LIFX_EMULATOR_PORT=56700 pytest

# Test against actual LIFX hardware on the default port
LIFX_EMULATOR_EXTERNAL=1 pytest
```

This is useful when:
- Testing against actual LIFX hardware on your network
- Running the emulator with custom configuration or device setup
- Debugging emulator behavior separately from the test suite

**Key Test Directories:**

Test files mirror source structure: `tests/test_devices/test_light.py` tests `src/lifx/devices/light.py`

```
tests/
├── test_protocol/          # Protocol header, serializer, generated packets, generator
├── test_network/           # Transport, discovery, connection, message, concurrent requests
│   └── test_mdns/          # mDNS DNS parser, transport, discovery
├── test_devices/           # Base, light, ceiling, hev, infrared, multizone, matrix
│   └── test_state_*.py     # State management tests per device type
├── test_api/               # Discovery, batch operations, errors, organization, themes
├── test_effects/           # Individual effect tests + registry, integration, capability filtering
├── test_theme/             # Theme, canvas, generators, library
├── test_animation/         # Animator, framebuffer, packets, orientation
├── test_color.py           # Color utilities and RGB roundtrip
├── test_onboard/           # SoftAP onboarding: machine, bulk, TLS client, verification, guide examples
├── test_products/          # Product registry
├── test_utils.py           # General utilities
└── typing/                 # Pyright-only fixtures (in pyright's include, never collected by pytest)
```

## Protocol Specification

The `protocol.yml` file is the **source of truth** from the official LIFX repository:

- **Source**: https://github.com/LIFX/public-protocol/blob/main/protocol.yml
- **DO NOT modify locally** - download updates from the official repository
- **NOT stored in repo** - downloaded on-demand by generator and parsed in-memory
- Defines: types, enums, fields, compound_fields, and packets with pkt_type/category
- Local quirks are allowed in generator.py to make the result more Pythonic

The file structure:

- **types**: Basic types (uint8, uint16, etc.)
- **enums**: Protocol enums (LightWaveform, Service, etc.)
- **fields**: Reusable field structures (HSBK, Rect)
- **compound_fields**: Complex nested structures (TileStateDevice)
- **packets**: Message definitions with pkt_type and category

Local generator quirks:

- **typed requests**: each Get subclasses `GetPacket["Category.StateXxx"]`, except the Gets in
  `CAPABILITY_GETS` (color, HEV, infrared, multizone, matrix, sensor and Thread), which ask about
  a capability some devices lack and which subclass `CapabilityGetPacket["Category.StateXxx"]`. Each Set (and
  `CopyFrameBuffer`) subclasses `SetPacket`, and `EchoRequest` subclasses
  `RequestPacket["Device.EchoResponse"]` (all in `protocol/base.py`).
  `DeviceConnection.request()` and `request_stream()` overload on them, so a Get resolves to
  `StateXxx`, a capability Get to `StateXxx | Device.StateUnhandled`, a Set to `Literal[True]` and
  Echo to `EchoResponse`. A Set or a plain Get answered with `StateUnhandled` raises
  `LifxUnsupportedCommandError` instead of returning, so only capability Gets go through
  `Device._raise_if_unhandled()`. `Light.GetColor` is a capability Get because a LIFX Switch
  answers it with `StateUnhandled`, which is what lets a GetColor broadcast find only lights. The
  runtime pairing still uses `STATE_TYPE` and `_packet_kind`. `RESPONSE_QUIRKS` holds pairings that
  are not name-based: `GetColorZones` resolves to `StateMultiZone | StateZone`, because a one-zone
  request is answered with `StateZone`. The replies after the first are generated as
  `_other_reply_types`, which `DeviceConnection` uses to decide which reply types to accept. The validator rejects any Get or Request without a response packet,
  so a new mapping that only works by name fails at generation time.
  `tests/typing/request_types.py` pins the resolved types through pyright
- **decoded labels**: `Packet.unpack()` decodes `label` and `*_label` fields to `str`
  (`is_label_field()` in `protocol/base.py`), so State packets declare them as `str`. Set packets
  keep `bytes`, which is what callers pass in
- **field name quirks**: Rename fields to avoid Python built-ins and improve readability:
  - `type` -> `effect_type` (type is a Python built-in; effect_type is more semantic for effect fields)
  - Field mappings preserve protocol names: `MultiZoneEffectSettings.effect_type` maps to protocol field `Type`
- **underscores**: Remove underscore from category names but maintain camel case so multi_zone
  becomes MultiZone
- **enum prefixes**: Strip the enum's own name from every member (`LIGHT_WAVEFORM_SAW` becomes
  `LightWaveform.SAW`). When LIFX use a different shared prefix, that prefix is stripped instead
  (`DEVICE_THREAD_ROLE_LEADER` becomes `ThreadRoutingRole.LEADER`), provided the enum has at
  least two members and none would be left empty
- **bit runs**: Consecutive `size_bits` entries (reserved or named) are packed into whole bytes
  with the first declared field in the least significant bits, the frame header's convention.
  `ThreadLinkHealth` is the only structure that uses them. The validator rejects a run that does
  not fill whole bytes
- **filtering**: Automatically skips Button and Relay items during generation:
  - Enums starting with "Button" or "Relay" are excluded
  - Fields starting with "Button" or "Relay" are excluded
  - Unions starting with "Button" or "Relay" are excluded
  - All packets in "button" and "relay" categories are excluded
  - This keeps the library focused on LIFX lighting devices
- **open enums**: Enums listed in `OPEN_ENUMS` get a `_missing_` hook, so an undocumented value
  the firmware reports unpacks to an `UNKNOWN_<n>` pseudo-member instead of raising, and packs
  back to the same value. `FirmwareEffect` and `TileEffectSkyType` are open: LIFX say effect
  replies are polymorphic by effect type until they rebuild the effect messages, and a Mirror
  running the button-started Color Sweep reports `sky_type` 13
- **no sensor or thread quirks**: the ambient light sensor packets (`SensorGetAmbientLight` 401,
  `SensorStateAmbientLight` 402) and the Thread packets (`ThreadGetInfo` 1200, `ThreadStateInfo`
  1201) were once injected locally but are now defined upstream in `protocol.yml`, so they are
  generated like any other packet. The generator contains no injection code for either
- **wifi access point packet**: `WifiSetAccessPoint` (305, 98-byte payload) and the `WifiInterface`
  and `WifiSecurity` enums are not in upstream `protocol.yml`, so `apply_wifi_access_point_quirk()`
  injects them, each only while absent, so an upstream definition would win unchanged. It is the
  only locally injected packet. The layout comes from two third-party sources, lifxjs `Protocol.md`
  and tserong's `onboard.py`. The fields are bytes, as `label` is on other packets, and the
  validator checks that the field sizes sum to the declared 98 bytes.
  The `Password` field carries `"sensitive": True`, so it is excluded from the dataclass repr and
  redacted in the `Packet.unpack()` debug log

Run `uv run python -m lifx.protocol.generator` to regenerate Python code.

## Products Registry

- **Source**: https://github.com/LIFX/products/blob/master/products.json
- **Auto-generated**: `src/lifx/products/registry.py` — update with `uv run python -m lifx.products.generator`
- **Key functions**: `get_product(product_id)` → `ProductInfo`, `get_device_class_name(product_id)` → class name string

**Device Type Detection** (`devices/detection.py` is the single source of truth, used by both `Device.connect()` and `DiscoveredDevice.create_device()`):
1. Ceiling product ID → `CeilingLight`
2. Mirror product ID → `MirrorLight`
3. Matrix capability → `MatrixLight`
4. Multizone → `MultiZoneLight`
5. Infrared → `InfraredLight`
6. HEV → `HevLight`
7. Color → `Light`
8. Relay/Button-only → `None` (filtered out)

## Known Limitations

- Button/Relay/Switch devices are explicitly out of scope (library focuses on lighting devices)
- Never update docs/changelog.md manually as it is auto-generated during the release process by the CI/CD workflow.
- If a field is user-visible, it must never be bytes. This means things like serial, label, location and group must always be converted to a string prior to storing it anywhere a user would be able to access it. Conversion to and from bytes should happen either as close to sending or receiving the packet as possible.

## Agent skills

### Issue tracker

Issues and specs live in GitHub Issues on this repo, managed with the `gh` CLI. See
`.claude/agent-skills/issue-tracker.md`.

### Triage labels

Uses the five default triage labels (`needs-triage`, `needs-info`, `ready-for-agent`,
`ready-for-human`, `wontfix`). See `.claude/agent-skills/triage-labels.md`.

### Domain docs

Single-context: `CONTEXT.md` at the repo root and ADRs in `.claude/adr/`. Neither lives under
`docs/`, which is published. See `.claude/agent-skills/domain.md`.

## Spike Findings

- **Spike findings for lifx-async** (implementation patterns, constraints, gotchas) → `Skill("spike-findings-lifx-async")`
