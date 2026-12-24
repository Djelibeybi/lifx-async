# Network Layer

The network layer provides low-level operations for communicating with LIFX devices over UDP.

For the consumer-facing discovery journey (`discover()`, `discover_udp()`,
`discover_mdns()`, targeted lookup, method selection and limitations), see the
[Discovery Guide](../user-guide/discovery.md). This page documents the
low-level discovery, transport and connection primitives underneath it.

## Discovery

Functions for discovering LIFX devices on the local network.

::: lifx.network.discovery.discover_devices
    options:
      show_root_heading: true
      heading_level: 3
      members_order: source

::: lifx.network.discovery.DiscoveredDevice
    options:
      show_root_heading: true
      heading_level: 3
      members_order: source

### DiscoveryResponse

Response dataclass from custom discovery broadcasts (using packets other than GetService).

::: lifx.network.discovery.DiscoveryResponse
    options:
      show_root_heading: true
      heading_level: 4
      members_order: source
      show_if_no_docstring: false

## mDNS discovery

The canonical low-level mDNS namespace is `lifx.network.discovery.mdns`.
The former `lifx.network.mdns` package remains as a thin import-compatibility
surface and contains no duplicate implementation.

::: lifx.network.discovery.mdns.discover_devices_mdns
    options:
      show_root_heading: true
      heading_level: 3
      members_order: source

## UDP Transport

Low-level UDP transport for sending and receiving LIFX protocol messages.

::: lifx.network.transport.UdpTransport
    options:
      show_root_heading: true
      heading_level: 3
      members_order: source
      show_if_no_docstring: false
      filters:
        - "!^_"

## Examples

### Device Discovery

```python
from lifx.network.discovery import discover_devices


async def main():
    # Discover all devices on the network
    async for device in discover_devices():
        print(f"Found: {device.serial} at {device.ip}")
        print(f"  Port: {device.port}")
```


## Concurrency

### Requests on a Single Connection

Each `DeviceConnection` correlates responses to their requests — a background receiver routes each reply to the request that sent it, so requests on one connection never mix:

```python
import asyncio
from lifx.network.connection import DeviceConnection
from lifx.protocol.packets import Light, Device


async def main():
    conn = DeviceConnection(serial="d073d5123456", ip="192.168.1.100")

    # Requests on the same connection (responses correlated per request)
    state = await conn.request(Light.GetColor())
    power = await conn.request(Light.GetPower())
    label = await conn.request(Device.GetLabel())

    # Connection automatically closes when done
    await conn.close()
```

### Concurrent Requests on Different Devices

```python
import asyncio
from lifx.network.connection import DeviceConnection


async def main():
    conn1 = DeviceConnection(serial="d073d5000001", ip="192.168.1.100")
    conn2 = DeviceConnection(serial="d073d5000002", ip="192.168.1.101")

    # Fully parallel - different UDP sockets
    result1, result2 = await asyncio.gather(
        conn1.request(Light.GetColor()),
        conn2.request(Light.GetColor())
    )

    # Clean up connections
    await conn1.close()
    await conn2.close()
```

## Connection Management

::: lifx.network.connection.DeviceConnection
    options:
      show_root_heading: true
      heading_level: 3
      members_order: source
      show_if_no_docstring: false

## Performance Considerations

### Connection Lifecycle

- Connections open lazily on first request
- Each device owns its own connection (no shared pool)
- Connections close explicitly via `close()` or context manager exit
- Low memory overhead (one UDP socket per device)
- A connection whose UDP endpoint dies is rebuilt on the next request. Only
  genuine endpoint death triggers this: a device that is asleep, slow or off
  the network produces per-datagram errors and ordinary request timeouts,
  which leave the socket alone.

### Response Handling

- Responses matched by source, sequence number and serial. A connection keeps one source ID and
  numbers every message it sends
- A reply whose type cannot answer the request is ignored
- Async generator-based streaming for efficient multi-response protocols
- Immediate exit for single-response requests (no wasted timeout)
- Unanswered requests are resent at widening intervals until the timeout

### Rate Limiting

The library **intentionally does not implement rate limiting** to keep the core library simple.
Applications should implement their own rate limiting if needed. According to the LIFX protocol
specification, devices can handle approximately 20 messages per second.
