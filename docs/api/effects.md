# Effects Reference

> **Looking for usage examples?** See the [Light Effects Guide](../user-guide/effects.md) for tutorials, common patterns, and best practices. This page covers the API surface only.

This reference guide provides comprehensive documentation for all effect classes in the Light Effects Framework.

## Table of Contents

- [Conductor](#conductor)
- [LIFXEffect (Base Class)](#lifxeffect-base-class)
- [FrameEffect (Base Class)](#frameeffect-base-class)
- [EffectRegistry](#effectregistry)
- [Effects](#effects): all software effects listed alphabetically

## Conductor

The `Conductor` class is the central orchestrator for managing light effects across multiple devices.

### Class Definition

```python
from lifx import Conductor

conductor = Conductor()
```

### Methods

#### `effect(light: Light) -> LIFXEffect | None`

Return the effect currently running on a device, or None if idle.

**Parameters:**

- `light` (Light): The device to check

**Returns:**

- `LIFXEffect | None`: Currently running effect instance, or None

**Example:**

```python
current_effect = conductor.effect(light)
if current_effect:
    print(f"Running: {type(current_effect).__name__}")
else:
    print("No effect running")
```

#### `start(effect, participants, *, enable_thread=False, brightness=None) -> None`

Start an effect on one or more lights.

Captures current light state, powers on if needed, and launches the effect. State is automatically restored when effect completes or `stop()` is called.

**Parameters:**

- `effect` (LIFXEffect): The effect instance to execute
- `participants` (`Sequence[Light | LightComponent]`): Lights and light components to apply the effect to
- `enable_thread` (bool): Stream frames to lights evidenced as Thread anyway (default `False`)
- `brightness` (`float | Sequence[float] | None`): The [level](#brightness-levels) each participant
  starts at: one for all of them, or one for each in the same order. By default a participant keeps
  the level of the effect this one replaces on it, and any other starts at 1.0

**Raises:**

- `ValueError`: If a level is not more than 0 and at most 1, the number of levels is not the number
  of participants, or the effect draws no frames. Nothing has changed on any light
- `LifxTimeoutError`: If light state capture times out
- `LifxDeviceNotFoundError`: If light becomes unreachable

**Example:**

```python
effect = EffectPulse(mode='blink', cycles=5)
await conductor.start(effect, [light1, light2])

# Each light at its own level
await conductor.start(EffectAurora(), [light1, light2], brightness=[0.4, 0.9])
```

#### `stop(lights: list[Light]) -> None`

Stop effects and restore light state.

Halts any running effects on the specified lights and restores them to their pre-effect state (power, color, zones). A light whose level `set_brightness()` changed gets its colors back at the last level set.

**Parameters:**

- `lights` (`list[Light]`): List of lights to stop

**Example:**

```python
# Stop specific lights
await conductor.stop([light1, light2])

# Stop all lights in a group
await conductor.stop(group.lights)
```

#### `add_lights(effect, lights, *, enable_thread=False, brightness=None) -> None`

Add lights to a running effect without restarting it. Captures state, creates animators (for FrameEffects), and registers lights as participants. Incompatible or already-running lights are skipped.

**Parameters:**

- `effect` (LIFXEffect): The effect to add lights to (must already be running)
- `lights` (`Sequence[Light | LightComponent]`): Lights and light components to add
- `enable_thread` (bool): Stream frames to lights evidenced as Thread anyway (default `False`)
- `brightness` (`float | Sequence[float] | None`): The [level](#brightness-levels) each added light
  starts at, as in `start()`. A light already running this effect is skipped and keeps its level

**Raises:**

- `ValueError`: If `brightness` is refused, as in `start()`

**Example:**

```python
await conductor.add_lights(effect, [new_light], brightness=0.5)
```

#### `remove_lights(lights: list[Light], restore_state: bool = True) -> None`

Remove lights from their running effect without stopping other participants. Closes animators, optionally restores state, and deregisters lights. If the last participant is removed, cancels the background task.

**Parameters:**

- `lights` (`list[Light]`): List of lights to remove
- `restore_state` (bool): Whether to restore pre-effect state (default `True`)

**Example:**

```python
# Remove and restore state
await conductor.remove_lights([light1])

# Remove without restoring
await conductor.remove_lights([light2], restore_state=False)
```

#### `set_brightness(light, brightness: float, duration: float = 0.0) -> None`

Set one participant's [level](#brightness-levels) while its effect runs. The effect carries on, and other participants are not affected. Returns once the change is set up, without waiting for a fade.

**Parameters:**

- `light` (`Light | LightComponent`): The participant to change. It must itself be a participant: a light component that a whole-light effect draws on is not one
- `brightness` (float): The level, more than 0 and at most 1
- `duration` (float): Seconds to fade over (default `0.0`, from the next frame)

**Raises:**

- `ValueError`: If `brightness` or `duration` is out of range
- `RuntimeError`: If no effect that draws frames runs on the participant itself on this Conductor

**Example:**

```python
await conductor.set_brightness(light, 0.3)
await conductor.set_brightness(light, 0.8, duration=5)
```

#### `brightness(light) -> float | None`

Return a participant's [level](#brightness-levels) now, part-way through a fade too. Returns `None` if no effect that draws frames runs on the participant itself.

**Parameters:**

- `light` (`Light | LightComponent`): The participant to query

#### `get_last_frame(light: Light) -> list[HSBK] | None`

Return the most recent HSBK frame sent to a device. For frame-based effects, returns the list of HSBK colors from the most recent `generate_frame()` call whose frame was sent, scaled by the participant's level. A frame held back because the device is still busy is not reported. For `EffectColorloop`, which writes once per step, it is the color of the moment. Returns `None` if no frame-based effect is running on the device, or none of its frames has been sent yet.

**Parameters:**

- `light` (Light): The device to query

**Returns:**

- `list[HSBK] | None`: Most recent frame colors, or None

**Example:**

```python
colors = conductor.get_last_frame(light)
if colors:
    avg_brightness = sum(c.brightness for c in colors) / len(colors)
    print(f"Average brightness: {avg_brightness:.1%}")
```

### Brightness Levels

A participant's level is what counts as full brightness for it. What the light is sent is the brightness the effect draws multiplied by the level, so zones and pixels keep their brightness relative to each other.

- A fade follows the half-sine curve that `Light.set_brightness()` uses.
- The effect ending restores the original colors with the brightest at the last level given to `set_brightness()`, or the level a fade was heading for. A starting level alone does not change what is restored.
- An effect that replaces another on the same participant keeps its level, its fade and the brightness to restore. An effect without frames, such as `EffectPulse`, passes them on to the next effect.
- A light component that takes over its share of a whole-light effect keeps the whole light's level, fade and brightness to restore, and so does the effect as it moves onto the other component. A whole light that takes over component effects starts at 1.0.

See [Brightness While an Effect Runs](../user-guide/effects.md#brightness-while-an-effect-runs) for examples.

### State Management

The conductor automatically handles:

1. **State Capture**: Power state, current color (HSBK), and multizone colors (if applicable)
2. **Power Management**: Powers on devices if needed for effect visibility
3. **Effect Execution**: Runs effect logic on all participants
4. **State Restoration**: Restores all captured state after effect completes, at the brightness last given to `set_brightness()` if any

### Timing Considerations

- State capture: <1 second per device (mostly network I/O)
- State restoration: 0.6-1.0 seconds per device (includes required 0.3s delays)
- All operations use concurrent execution for multiple devices

---

## LIFXEffect (Base Class)

Abstract base class for all light effects. Subclass this to create custom effects.

### Class Definition

```python
from lifx import LIFXEffect

class MyEffect(LIFXEffect):
    def __init__(self, power_on: bool = True):
        super().__init__(power_on=power_on)

    async def async_play(self) -> None:
        # Custom effect logic here
        pass
```

### Attributes

#### `power_on` (bool)

Whether to power on devices during effect.

#### `conductor` (Conductor | None)

Reference to the conductor managing this effect. Set automatically by conductor.

#### `participants` (`list[Light]`)

List of lights participating in the effect. Set automatically by conductor.

### Methods

#### `async_perform(participants: list[Light]) -> None`

Perform common setup and play the effect. Called by conductor.

**Do not override this method.** Override `async_play()` instead.

#### `async_play() -> None` (abstract)

Play the effect logic. **Override this in subclasses.**

This is where you implement your custom effect behavior.

**Example:**

```python
async def async_play(self) -> None:
    # Flash all lights 3 times
    for _ in range(3):
        await asyncio.gather(*[
            light.set_brightness(1.0) for light in self.participants
        ])
        await asyncio.sleep(0.3)
        await asyncio.gather(*[
            light.set_brightness(0.0) for light in self.participants
        ])
        await asyncio.sleep(0.3)

    # Restore via conductor
    if self.conductor:
        await self.conductor.stop(self.participants)
```

#### `from_poweroff_hsbk(light: Light) -> HSBK`

Return startup color when light is powered off.

**Override this** to customize the color used when powering on a light.

Matrix lights (including Ceiling and Mirror) are powered on without a startup
colour, so this is not called for them.

**Default behavior:** Returns random hue, full saturation, zero brightness, neutral white.

**Example:**

```python
async def from_poweroff_hsbk(self, light: Light) -> HSBK:
    # Always start with red
    return HSBK.from_rgb(1.0, 0.0, 0.0)
```

#### `inherit_prestate(other: LIFXEffect) -> bool`

Superseded: the Conductor no longer consults `inherit_prestate()`. A new effect that replaces a running one always inherits that run's original prior state, so stopping it restores what was there before any effect. The method stays for compatibility; overriding it has no effect.

### Creating Custom Effects

See the [Custom Effects Guide](../user-guide/effects-custom.md) for detailed instructions on creating your own effects.

---

## FrameEffect (Base Class)

Abstract base class for frame-generator effects. Extends [LIFXEffect](#lifxeffect-base-class) with a frame loop driven by the animation module. Subclass this to create effects that generate color frames at a fixed FPS.

### Class Definition

```python
from lifx import FrameEffect, FrameContext, HSBK

class MyEffect(FrameEffect):
    def __init__(self, power_on: bool = True):
        super().__init__(power_on=power_on, fps=30.0, duration=None)

    @property
    def name(self) -> str:
        return "my_effect"

    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        # Return pixel_count colors
        hue = (ctx.elapsed_s * 60) % 360
        return [HSBK(hue=hue, saturation=1.0, brightness=0.8, kelvin=3500)] * ctx.pixel_count
```

### Parameters

#### `power_on` (bool, default: `True`)

Whether to power on devices during effect.

#### `fps` (float, default: `30.0`)

Frames per second. Must be positive. Higher FPS means smoother animation but more network traffic. The Conductor passes `duration_ms = 1500 / fps` to the Animator so devices smoothly interpolate between frames.

#### `duration` (float | None, default: `None`)

Effect duration in seconds. If `None`, runs indefinitely until stopped. Must be positive if set.

### FrameContext

Frozen dataclass passed to `generate_frame()` with timing and layout info:

```python
@dataclass(frozen=True)
class FrameContext:
    elapsed_s: float    # Seconds since effect started
    device_index: int   # Index in participants list (a Mirror's two rings share one)
    pixel_count: int    # Number of pixels (1 for light, N for zones, W*H for matrix)
    canvas_width: int   # Width (pixel_count for 1D, W for matrix)
    canvas_height: int  # Height (1 for 1D, H for matrix)
    wraps: bool = False # True for a ring canvas (Mirror), where the last pixel
                        # sits next to the first
```

Rainbow and Spin read `wraps` so a ring shows no seam or false end: Spin
spreads its palette round the ring without repeating a colour. Cylon's eye bounces on a ring
as on a strip.

### Methods

#### `generate_frame(ctx: FrameContext) -> list[HSBK]` (abstract)

Generate a frame of colors for one device. Called once per device per frame. **Override this in subclasses.**

**Parameters:**

- `ctx` (FrameContext): Frame context with timing and layout info

**Returns:**

- `list[HSBK]`: Colors matching `ctx.pixel_count`

Draw as if every participant were at full brightness. The frame loop scales the frame by the participant's [level](#brightness-levels), including when a subclass overrides `generate_protocol_frame()`.

#### `async_setup(participants: list[Light]) -> None`

Optional hook called before the frame loop starts. Override to perform async setup like fetching initial colors.

#### `async_play() -> None`

Runs the frame loop. **Do not override** — implement `generate_frame()` instead.

#### `stop() -> None`

Signal the frame loop to stop.

#### `close_animators() -> None`

Release every borrowed Animator and clear the list. Called by the Conductor during cleanup. Each
light's own Animator stays open.

### Device Type Support

FrameEffect works across all device types through each light's own Animator, `light.animator`:

- **Light**: 1 pixel via SetColor packets
- **MultiZoneLight**: N pixels via SetExtendedColorZones
- **MatrixLight**: W×H pixels via Set64 packets

### Creating Custom FrameEffects

See the [Custom Effects Guide](../user-guide/effects-custom.md#frame-based-effects-frameeffect) for detailed instructions.

---

## EffectRegistry

Central registry for discovering and querying available effects. Enables consumers like Home Assistant to dynamically find and present available effects based on device type.

### Usage

```python
from lifx import get_effect_registry, DeviceType, DeviceSupport

registry = get_effect_registry()
```

### `get_effect_registry() -> EffectRegistry`

Returns the default registry pre-populated with all software effects. Lazily initialized on first call.

### EffectRegistry Methods

#### `effects -> list[EffectInfo]`

Property returning all registered effects.

#### `get_effect(name: str) -> EffectInfo | None`

Look up an effect by name.

#### `get_effects_for_device(device: Light | LightComponent) -> list[tuple[EffectInfo, DeviceSupport]]`

Get effects compatible with a specific light or light component. Classifies the device automatically and returns RECOMMENDED + COMPATIBLE entries, sorted with RECOMMENDED first.

A light component (such as `mirror.front` or `ceiling.uplight`) classifies by what it draws on:

- A Mirror ring (`mirror.front` or `mirror.back`) classifies as `MIRROR`.
- A Ceiling downlight classifies as `MATRIX`.
- A Ceiling uplight, which is a single pixel, classifies as `LIGHT`. Embers and plasma are also left out for it, because they refuse the Ceiling it belongs to.

A light component can only take part in an effect that draws frames, so effects that draw none (such as pulse) are left out for a light component.

#### `get_effects_for_device_type(device_type: DeviceType) -> list[tuple[EffectInfo, DeviceSupport]]`

Get effects compatible with a device type category.

### DeviceType Enum

| Value | Description |
|-------|-------------|
| `LIGHT` | Single bulb (Light, InfraredLight, HevLight) |
| `MULTIZONE` | Strip/beam (MultiZoneLight) |
| `MATRIX` | Tile/candle/ceiling (MatrixLight, CeilingLight); a Mirror is not included |
| `MIRROR` | Mirror (MirrorLight), whose two rings are each a 25-pixel line that wraps |

### DeviceSupport Enum

| Value | Description |
|-------|-------------|
| `RECOMMENDED` | Optimal visual experience for this device type |
| `COMPATIBLE` | Works, but may not showcase the effect's full potential |
| `NOT_SUPPORTED` | Filtered out (not useful on this device type) |

### EffectInfo Dataclass

```python
@dataclass(frozen=True)
class EffectInfo:
    name: str                                        # e.g. "flicker"
    effect_class: type[LIFXEffect]                   # e.g. EffectFlicker
    description: str                                 # Human-readable one-liner
    device_support: dict[DeviceType, DeviceSupport]  # Per-type support
```

### Effect Support Matrix

| Effect | Light | MultiZone | Matrix | Mirror |
|--------|-------|-----------|--------|--------|
| aurora | COMPATIBLE | RECOMMENDED | RECOMMENDED | RECOMMENDED |
| colorloop | RECOMMENDED | COMPATIBLE | COMPATIBLE | COMPATIBLE |
| cylon | COMPATIBLE | RECOMMENDED | — | RECOMMENDED |
| double_slit | — | RECOMMENDED | — | RECOMMENDED |
| embers | COMPATIBLE | RECOMMENDED | — | RECOMMENDED |
| fireworks | — | RECOMMENDED | — | RECOMMENDED |
| flicker | RECOMMENDED | RECOMMENDED | RECOMMENDED | RECOMMENDED |
| jacobs_ladder | — | RECOMMENDED | — | RECOMMENDED |
| newtons_cradle | — | RECOMMENDED | — | RECOMMENDED |
| pendulum_wave | — | RECOMMENDED | — | RECOMMENDED |
| plasma | COMPATIBLE | RECOMMENDED | — | RECOMMENDED |
| plasma2d | — | — | RECOMMENDED | — |
| progress | — | RECOMMENDED | — | RECOMMENDED |
| pulse | RECOMMENDED | RECOMMENDED | RECOMMENDED | RECOMMENDED |
| rainbow | COMPATIBLE | RECOMMENDED | RECOMMENDED | RECOMMENDED |
| ripple | — | RECOMMENDED | — | RECOMMENDED |
| rule30 | — | RECOMMENDED | — | RECOMMENDED |
| rule_trio | — | RECOMMENDED | — | RECOMMENDED |
| sine | COMPATIBLE | RECOMMENDED | — | RECOMMENDED |
| sonar | — | RECOMMENDED | — | RECOMMENDED |
| spectrum_sweep | COMPATIBLE | RECOMMENDED | — | RECOMMENDED |
| spin | COMPATIBLE | RECOMMENDED | — | RECOMMENDED |
| sunrise | — | — | RECOMMENDED | — |
| sunset | — | — | RECOMMENDED | — |
| twinkle | RECOMMENDED | RECOMMENDED | COMPATIBLE | RECOMMENDED |
| wave | COMPATIBLE | RECOMMENDED | — | RECOMMENDED |

### Examples

```python
from lifx import get_effect_registry, DeviceType

registry = get_effect_registry()

# List all effects
for info in registry.effects:
    print(f"{info.name}: {info.description}")

# Get effects for multizone strips
for info, support in registry.get_effects_for_device_type(DeviceType.MULTIZONE):
    print(f"{info.name} ({support.value})")

# Get effects for a specific device
for info, support in registry.get_effects_for_device(my_light):
    print(f"{info.name}: {support.value}")
```

---

## Effects

All software effect classes, listed alphabetically. Effects adapted from [pkivolowitz/lifx](https://github.com/pkivolowitz/lifx) by Perry Kivolowitz are noted in their docstrings.

### EffectAurora

::: lifx.effects.EffectAurora
    options:
      show_source: false
      heading_level: 4

---

### EffectColorloop

Pass `palette=` to step through those colours instead of turning the hue;
`period` then becomes the seconds for one pass through the palette. With a
palette, `spread` acts only as an on/off switch (non-zero offsets each light's
starting colour, zero starts them together) and `change` is ignored.

Each write is scaled by the [level](#brightness-levels) due when the write ends.
A level changed part-way through a step is written at once, and a fade that ends
part-way through one gets a write that ends with it.

::: lifx.effects.EffectColorloop
    options:
      show_source: false
      heading_level: 4

---

### EffectCylon

::: lifx.effects.EffectCylon
    options:
      show_source: false
      heading_level: 4

---

### EffectDoubleSlit

::: lifx.effects.EffectDoubleSlit
    options:
      show_source: false
      heading_level: 4

---

### EffectEmbers

::: lifx.effects.EffectEmbers
    options:
      show_source: false
      heading_level: 4

---

### EffectFireworks

::: lifx.effects.EffectFireworks
    options:
      show_source: false
      heading_level: 4

---

### EffectFlicker

Renamed from `EffectFlame`, which clashed with the firmware Flame effect run by matrix lights.
`EffectFlame` remains importable as a deprecated alias, emitting a `DeprecationWarning`, until
the next major version.

::: lifx.effects.EffectFlicker
    options:
      show_source: false
      heading_level: 4

---

### EffectJacobsLadder

::: lifx.effects.EffectJacobsLadder
    options:
      show_source: false
      heading_level: 4

---

### EffectNewtonsCradle

::: lifx.effects.EffectNewtonsCradle
    options:
      show_source: false
      heading_level: 4

---

### EffectPendulumWave

::: lifx.effects.EffectPendulumWave
    options:
      show_source: false
      heading_level: 4

---

### EffectPlasma

::: lifx.effects.EffectPlasma
    options:
      show_source: false
      heading_level: 4

---

### EffectPlasma2D

::: lifx.effects.EffectPlasma2D
    options:
      show_source: false
      heading_level: 4

---

### EffectProgress

::: lifx.effects.EffectProgress
    options:
      show_source: false
      heading_level: 4

---

### EffectPulse

::: lifx.effects.EffectPulse
    options:
      show_source: false
      heading_level: 4

---

### EffectRainbow

::: lifx.effects.EffectRainbow
    options:
      show_source: false
      heading_level: 4

---

### EffectRipple

::: lifx.effects.EffectRipple
    options:
      show_source: false
      heading_level: 4

---

### EffectRule30

::: lifx.effects.EffectRule30
    options:
      show_source: false
      heading_level: 4

---

### EffectRuleTrio

::: lifx.effects.EffectRuleTrio
    options:
      show_source: false
      heading_level: 4

---

### EffectScroll

Matrix lights only; the Mirror is not supported. Moves the painted image one
column every 1.25 seconds, as the LIFX app does for a MOVE mood.

- `frame=` takes per-tile row-major colours in chain order. Without it, the
  tiles are read once when the effect starts.
- `vertical=True` moves whole rows down the light instead of shifting each
  row sideways. The app does this for stripe moods on every Candle and the
  Tube.
- A Tile chain scrolls as one canvas in chain order.

```python
from lifx.effects import EffectScroll

await conductor.start(EffectScroll(), [light])
await conductor.start(EffectScroll(vertical=True), [tube])
```

::: lifx.effects.EffectScroll
    options:
      show_source: false
      heading_level: 4

---

### EffectSine

::: lifx.effects.EffectSine
    options:
      show_source: false
      heading_level: 4

---

### EffectSonar

::: lifx.effects.EffectSonar
    options:
      show_source: false
      heading_level: 4

---

### EffectSpectrumSweep

::: lifx.effects.EffectSpectrumSweep
    options:
      show_source: false
      heading_level: 4

---

### EffectSpin

::: lifx.effects.EffectSpin
    options:
      show_source: false
      heading_level: 4

---

### EffectSunrise

::: lifx.effects.EffectSunrise
    options:
      show_source: false
      heading_level: 4

---

### EffectSunset

::: lifx.effects.EffectSunset
    options:
      show_source: false
      heading_level: 4

---

### EffectTwinkle

::: lifx.effects.EffectTwinkle
    options:
      show_source: false
      heading_level: 4

---

### EffectWave

::: lifx.effects.EffectWave
    options:
      show_source: false
      heading_level: 4

---

## See Also

- [Light Effects Guide](../user-guide/effects.md) — Usage examples, common patterns, and best practices
- [Effects Gallery](../user-guide/effects-gallery.md) — Animated previews of all effects
- [Custom Effects](../user-guide/effects-custom.md) — Creating your own effects
- [Effect API Changes](../migration/effect-api-changes.md) — Migration guide for breaking changes
- [Architecture](../architecture/effects-architecture.md) — How the system works
- [Troubleshooting](../user-guide/effects-troubleshooting.md) — Common issues and solutions
