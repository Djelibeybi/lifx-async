# Frequently Asked Questions

## General

### What is lifx-async?

lifx-async is a modern, async Python library for controlling LIFX smart lighting devices over your local
network. It provides a type-safe, high-performance interface for device discovery, color control,
effects, and more.

### Which devices are supported?

lifx-async supports all LIFX lighting products, including:

- **Light**: A19, BR30, Downlight, etc.
- **HEV**: Clean
- **Infrared**: Nightvision
- **Multizone**: LIFX Z, Beam, Neon, String
- **Matrix**: LIFX Tile, Candle, Ceiling, Path, Spot

LIFX Switches are out of scope for this lighting-focused library and are
therefore not supported.

### Do I need cloud access?

No! lifx-async communicates directly with devices over your local network. No cloud connection or LIFX
account required.

### What Python versions are supported?

Python 3.11 or higher is required.

## Installation & Setup

### How do I install lifx-async?

```bash
# Using uv (recommended)
uv pip install lifx-async

# Or using pip
pip install lifx-async
```

See the [Installation Guide](getting-started/installation.md) for more options.

### Why can't discovery find my devices?

Common issues:

1. **Same Network**: Ensure your computer and LIFX devices are on the same network
1. **Firewall**: Check firewall settings allow UDP broadcasts
1. **Timeout**: Try increasing timeout: `discover(timeout=30.0)`
1. **Router**: Some routers block broadcast packets - try direct connection

A single discovery call already re-broadcasts automatically on an escalating
schedule, so increasing `timeout` — not calling discovery repeatedly — is the
right fix for devices that are slow to respond.

**Workaround** - Connect directly using IP and serial:

```python
async with Light(serial="d073d5000000", ip="192.168.1.100") as light:
    await light.set_color(Colors.BLUE)
```

### Do I need to know my device's IP address?

No! Discovery finds devices automatically:

```python
from lifx import discover

async for device in discover():
    print(f"Found {device.serial} at {device.ip}")

```

If you do know the IP, you can connect directly for faster connection.

## Usage

### How do I control multiple lights at once?

Use `DeviceGroup` for batch operations:

```python
from lifx import discover, DeviceGroup, Colors

devices = []
async for device in discover():
    devices.append(device)
group = DeviceGroup(devices)

# All lights at once
await group.set_power(True)
await group.set_color(Colors.BLUE)
await group.set_brightness(0.5)
```

### How do I set a specific RGB color?

Use `HSBK.from_rgb()`:

```python
from lifx import HSBK

# Create color from RGB (0.0-1.0)
purple = HSBK.from_rgb(0.5, 0.0, 0.5)
await light.set_color(purple)

# Full brightness magenta
color = HSBK.from_rgb(1.0, 0.0, 1.0)
```

### Can I control lights concurrently?

Yes! Use `asyncio.gather()`:

```python
import asyncio

# Control multiple lights in parallel
await asyncio.gather(
    light1.set_color(Colors.RED),
    light2.set_color(Colors.GREEN),
    light3.set_color(Colors.BLUE),
)
```

### How do I find a specific device?

By label:

```python
from lifx import find_by_label

async for device in find_by_label("Bedroom"):
    print(f"Found: {device.serial}")
```

By serial number:

```python
device = await find_by_serial("d073d5123456")
```

### What are the available color presets?

See [`Colors`](api/colors.md#lifx.color.Colors) for the complete list:

```python
from lifx import Colors

# Primary colors
Colors.RED, Colors.GREEN, Colors.BLUE

# White variants
Colors.WARM, Colors.COOL, Colors.DAYLIGHT

# Pastels
Colors.PASTEL_BLUE, Colors.PASTEL_PINK
```

### How do I create smooth transitions?

Use the `duration` parameter (in seconds):

```python
# Fade to blue over 2 seconds
await light.set_color(Colors.BLUE, duration=2.0)

# Fade brightness over 3 seconds
await light.set_brightness(0.5, duration=3.0)
```

### Can I create pulsing waveforms?

Yes! Use the `pulse()` or `breathe()` methods:

```python
# Pulse red 5 times
await light.pulse(Colors.RED, period=1.0, cycles=5)

# Breathe blue 10 times
await light.breathe(Colors.BLUE, period=2.0, cycles=10)
```

## Performance

### Is lifx-async fast?

Yes! Key performance features:

- **Async I/O**: Non-blocking operations
- **Lazy Connections**: Auto-open on first request, reuse for all operations
- **Non-volatile State Caching**: Reduces redundant network requests
- **Concurrent Devices**: Operations on different devices run in parallel
- **Response Correlation**: Per-request response routing prevents response mixing on the same connection

### How is state stored?

Selected device properties that are considered non-volatile, including product ID
and firmware version are cached after they are fetched for the first time.
Properties return `None` if no value has been fetched yet:

```python
# Check cached semi-static state (label, version, firmware, etc.)
label = light.label
if label:
    # Use cached label value
    print(f"Cached label: {label}")
else:
    # No cached value, fetch from device
    label = await light.get_label()
```

**Note**: Volatile state (power, color, hev_cycle, zones, tile_colors) is **not** cached and must always be fetched using `get_*()` methods.

To always get fresh data:

```python
# Use get_* methods to always fetch from device
# get_color() returns all three values in one call
color, power, label = await light.get_color()  # Returns (color, power, label)

# Or fetch specific info separately
version = await light.get_version()  # Get firmware and hardware version
```

If you use a light as an async context manager, it will automatically populate
all of the non-volatile properties:

```python
async with Light(serial="d073d5000000", ip="192.168.1.100") as light:
    print(f"{light.label} is a {light.model} and is in the {light.group} group.")
```

### Can I control devices from multiple computers?

Yes! lifx-async doesn't require exclusive access. Multiple instances (even on different computers) can
control the same devices.

### Why is the first command after idle slower on newer devices?

Gen4 devices use WiFi power-save while idle, which adds a sub-250 ms wake tail
to the first command after roughly a minute or more of inactivity.
On healthy networks, zero packets are lost — it is a small, bounded latency
cost, not a reliability problem.
lifx-async deliberately ships no keepalive daemon: whether to poll periodically
to avoid the wake tail is your application's choice. See
[Gen4 Power-Save Wake Tail](user-guide/troubleshooting.md#gen4-power-save-wake-tail)
for the full guidance, including how to identify gen4 devices and an optional
polling recipe.

### Why does setup take longer on my Color 1000?

Lights on host firmware major version 1, such as the Color 1000 and Color 1000 BR30, reboot when a
request reaches them while they are still answering the previous one. lifx-async sends them one
request at a time, with a 20 ms pause after each answer, through one queue shared by every
connection to the light in your process. Setup on these lights takes a few hundred milliseconds
rather than about 50 ms, and the light stays up. `device.serialized` is `True` for these lights.

Until the library knows a light's firmware, it treats the light the same way, and setup asks for
the host firmware alone first. A newer light then runs the rest of setup in parallel, so it pays
about one extra round trip on first contact. If you store `device.serialized` for each light,
pass it back as `serialized=` to the constructor, `from_ip()` or `connect()` to skip that first
request. A reply from the light always outranks the value you pass.

## Troubleshooting

### I get `LifxTimeoutError`

Common causes:

1. **Device offline**: Check device is powered and connected
1. **Network issues**: Verify network connectivity
1. **Firewall**: Ensure UDP port 56700 is open
1. **Timeout too short**: Increase timeout value

### Connection fails with `LifxConnectionError`

Try:

1. **Restart device**: Power cycle the LIFX device
1. **Check IP**: Verify IP address is correct
1. **Firewall**: Check firewall allows UDP 56700
1. **Network**: Ensure same subnet

### Effects don't work as expected

Make sure you're using the correct duration/period values:

```python
# Period is in seconds
await light.pulse(Colors.RED, period=1.0, cycles=5)

# Duration is in seconds (milliseconds * 1000)
await light.set_color(Colors.BLUE, duration=2.0)
```

### Type checker errors

lifx-async is fully type-hinted. If you get type errors:

1. Ensure you're using Python 3.11+
1. Update your type checker (Pyright, mypy)
1. Check you're using correct types

## Development

### How do I contribute?

Quick start:

1. Fork the repository
1. Create a feature branch
1. Make your changes with tests
1. Submit a pull request

### How do I run tests?

```bash
uv run --frozen pytest
```

### How do I generate protocol code?

```bash
uv run python -m lifx.protocol.generator
```

This downloads the latest `protocol.yml` from LIFX and regenerates Python code.

### Where is the protocol specification?

The official LIFX protocol specification is at:
https://github.com/LIFX/public-protocol/blob/main/protocol.yml

lifx-async automatically downloads and generates Python code from this specification.

## Advanced

### Can I use lifx-async without async?

No.

### How do I access low-level protocol?

```python
from lifx.network.connection import DeviceConnection
from lifx.protocol.packets import Light
from lifx.protocol.protocol_types import LightHsbk

# Create a packet directly
packet = Light.SetColor(
    color=LightHsbk(hue=32768, saturation=65535, brightness=52428, kelvin=3500),
    duration=1000,  # milliseconds (uint32)
)

# Send via connection
async with DeviceConnection(serial, ip) as conn:
    await conn.request(packet)  # True once acknowledged
    state = await conn.request(Light.GetColor())  # StateColor | StateUnhandled
    power = await conn.request(Light.GetPower())  # StatePower
```

`request()` is typed by the packet you send. Most Gets, such as `Light.GetPower` or
`Device.GetLabel`, resolve to their State packet, and raise `LifxUnsupportedCommandError` if the
device answers with `StateUnhandled`. A Get for a capability some devices lack, such as color,
infrared, HEV, multizone or matrix, resolves to its State packet or `Device.StateUnhandled`, which
a device without the capability sends instead. A LIFX Switch, for example, answers `GetColor` with
`StateUnhandled`. Check for `StateUnhandled` with `isinstance()` before reading its fields. A Set
resolves to `True` once the device acknowledges it, and also raises `LifxUnsupportedCommandError`
if the device answers with `StateUnhandled`. `Device.EchoRequest` resolves to
`Device.EchoResponse`.

### How does connection management work?

Each device owns its own connection that opens lazily on first request. The connection is reused for
all subsequent operations on that device. Connections are automatically closed when you exit the
device's context manager, or you can manually call `await device.connection.close()`.

## Still have questions?

- **Documentation**: Browse the [API Reference](api/index.md)
- **Issues**: Report bugs on [GitHub Issues](https://github.com/Djelibeybi/lifx-async/issues)
- **Discussions**: Ask questions in
  [GitHub Discussions](https://github.com/Djelibeybi/lifx-async/discussions)
