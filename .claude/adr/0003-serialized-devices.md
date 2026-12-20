---
status: accepted (implemented in #369)
---

# Serialize requests to devices with host firmware major version 1

LIFX Color 1000 and Color 1000 BR30 bulbs on host firmware 1.22 reboot when a
request arrives while they are still answering the previous one, and our parallel
setup burst (six requests within about 2 ms) triggers it every time. In Home
Assistant that became a reboot loop. We therefore treat a device as a serialized
device whenever its host firmware major version is 1 or not yet known: it gets
one request at a time, held from the first send until the request completes or
times out, with 20 ms after each completion before the next send. The queue lives in
one process-wide registry keyed by serial, with the address as a fallback key that
resolves to the serial once a reply reveals it. Requests already in flight or waiting
on the address key then move to the serial's queue, so every connection to the bulb
shares one queue. That includes the extra connections that `Device.connect()`,
temporary connections and HA reloads open.

The verdict is learned from any StateHostFirmware reply on any connection and kept
until a newer reply replaces it. A caller that already knows the firmware (HA can
store it per bulb, because 1.x bulbs cannot be upgraded to 2.x and 2.x cannot be
downgraded) passes `serialized=` to the constructor or `connect()`, or sets the
property. That hint only fills an unknown or replaces another hint. An observed reply
always outranks it, with a warning when they disagree.

## Considered Options

- **A lock per `DeviceConnection`.** Rejected: the reporter measured it in HA and a
  bulb still rebooted, because several connections reach the same bulb.
- **A hand-maintained product list in `products/quirks.py`.** Rejected: the first
  burst goes out before the product is known, so it would need the
  serialize-until-known rule anyway. A firmware rule also covers untested 1.x
  products.
- **Serialize every device.** Rejected: it costs every healthy device about 0.2 s of
  setup and slows software effects, all for a small share of bulbs.
- **Keying by address only** (the reporter's workaround). Rejected: an address
  change splits one bulb across two queues.

## Consequences

- Setup on a device of unknown firmware sends GetHostFirmware alone first. When the
  reply shows major >= 2, every waiting request is released at once, so a healthy
  device pays about one extra round trip.
- Time spent waiting in the queue counts against the caller's timeout. A request
  whose deadline passes while it waits raises `LifxTimeoutError` and is never sent.
- A serialized bulb takes at most one request per round trip plus 20 ms. Every
  request a connection sends goes through the gate.
- Discovery (GetService broadcasts, the `find_by_ip()` probe, mDNS) stays outside the
  gate. The `fast` multizone send needs firmware of at least 2.77, so it never
  reaches a serialized device.
- The Animator sends frames over its own socket, so it would bypass the gate. On a
  device known to be on host firmware 1.x, from a reply or a hint, `prepare()`,
  `for_light()` and `send_frame()` raise `LifxUnsupportedCommandError` unless the
  caller opts in with `enable_serialized=True`, the same way `enable_thread` works for
  Thread devices. A device whose firmware is not known yet is not refused, so a caller
  that streams before setup has run can still reach a 1.x bulb.
- Frame-streaming effects in the effects conductor draw through Animator writers, so
  they leave a light known to be on 1.x out with a warning rather than stream to it;
  a fallback writer through the gate would hold up every other request to the bulb.
  The color loop writes once per step through the gate and still runs.
- The registry is process-wide and must not bind to one event loop, for the same
  reason `DeviceConnection` avoids `asyncio.Lock`.
