"""Per-device request gate for serialized devices.

LIFX bulbs on host firmware major version 1 (the Color 1000 and Color 1000
BR30 on 1.22, for example) reboot when a request reaches them while they are
still answering the previous one. A *serialized device* therefore gets one
request at a time, held from its first send until it completes, times out or
its stream closes, with ``SERIALIZED_REQUEST_GAP`` after each completion before
the next send. See ``.claude/adr/0003-serialized-devices.md``.

One process-wide registry holds a gate per device, keyed by serial, so every
``DeviceConnection`` to the same bulb shares one queue however it was opened.
A connection opened by address alone (the all-zero placeholder serial) uses
the gate its address points to, or a gate keyed by the address until a reply
reveals the serial. That gate is then merged into the serial's gate, requests
in flight and waiting included, so the device still has a single queue.

Each gate holds one of three verdicts:

- ``None``: the firmware is not known yet. Requests go one at a time.
- ``True``: host firmware major version 1. Requests go one at a time.
- ``False``: any other major version. Requests pass at once, exactly as they
  would with no gate.

A verdict seen in a ``StateHostFirmware`` reply always outranks a caller's
hint, and a WARNING is logged when the two disagree.

Nothing here binds to an event loop. A waiter makes a future on its own
running loop and is woken through that future's loop, so the same device can
be used from several loops in turn, the reason ``DeviceConnection`` avoids
``asyncio.Lock``.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from typing import Final

_LOGGER = logging.getLogger(__name__)

#: Seconds between one request to a serialized device completing and the next
#: being sent. 20 ms is the only gated value measured on a Color 1000 BR30
#: (home-assistant/core #198033): one request in flight with this gap passed
#: 6/6, while sends spaced 5 ms apart still crashed 1 in 3. Read at runtime,
#: so tests can patch it.
SERIALIZED_REQUEST_GAP: float = 0.020

#: The host firmware major version that marks a serialized device.
SERIALIZED_FIRMWARE_MAJOR: Final = 1

_PLACEHOLDER_SERIAL: Final = "000000000000"

#: Canonical identity of a UDP endpoint: unscoped host, port, IPv6 scope id.
#: Matches ``lifx.network.connection._EndpointKey``.
EndpointKey = tuple[str, int, int]

# One lock guards the registry and every gate in it. Held only for short,
# non-blocking bookkeeping, never across an await.
_LOCK = threading.Lock()

_WAITING: Final = 0
_OWNER: Final = 1  # the gate was handed to this waiter
_PASS: Final = 2  # the gate turned parallel; go without holding it
_GONE: Final = 3  # timed out, cancelled or its loop closed


class _Waiter:
    """One request queued on a gate."""

    __slots__ = ("future", "state")

    def __init__(self, future: asyncio.Future[None]) -> None:
        self.future = future
        self.state = _WAITING


def _wake(waiter: _Waiter) -> bool:
    """Resolve a waiter's future through its own loop.

    Returns:
        False if the waiter's loop is closed, so it can never run.
    """
    future = waiter.future
    try:
        future.get_loop().call_soon_threadsafe(_resolve, future)
    except RuntimeError:  # the waiter's loop has closed
        return False
    return True


def _resolve(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


def is_serialized_firmware(version_major: int) -> bool:
    """Whether a host firmware major version marks a serialized device."""
    return version_major == SERIALIZED_FIRMWARE_MAJOR


class DeviceGate:
    """The request gate for one device.

    Use :func:`gate_for` to get one; never construct it directly.

    An address-keyed gate that learns its serial is merged into the serial's
    gate: its holders, waiters and gap move across and it forwards to that
    gate from then on, so a device never has two live queues.
    """

    __slots__ = (
        "_hint",
        "_holders",
        "_merged_into",
        "_name",
        "_next_start",
        "_observed",
        "_waiters",
    )

    def __init__(self, name: str) -> None:
        self._name = name
        self._observed: bool | None = None
        self._hint: bool | None = None
        # Requests holding this gate. Only ever 0 or 1, except after merging
        # two gates that each had a request in flight.
        self._holders = 0
        # monotonic time before which the next send must not start
        self._next_start = 0.0
        self._waiters: deque[_Waiter] = deque()
        # The gate this one was merged into, if any.
        self._merged_into: DeviceGate | None = None

    def _live(self) -> DeviceGate:
        """The gate that now holds this device's queue."""
        gate = self
        while gate._merged_into is not None:
            gate = gate._merged_into
        return gate

    @property
    def serialized(self) -> bool | None:
        """The effective verdict: observed if seen, else the hint, else None."""
        gate = self._live()
        if gate._observed is not None:
            return gate._observed
        return gate._hint

    def _gating(self) -> bool:
        return self.serialized is not False

    async def acquire(self, deadline: float) -> Lease | None:
        """Wait for this device's turn, if the device is gated.

        Args:
            deadline: ``time.monotonic()`` value by which the request must be
                sent. Time spent waiting counts against it.

        Returns:
            A lease to release once the request has completed, or None when
            the device is not gated (it passes at once).

        Raises:
            TimeoutError: If the deadline passes before the request's turn.
                The request must not be sent.
        """
        loop = asyncio.get_running_loop()
        waiter: _Waiter | None
        with _LOCK:
            gate = self._live()
            if not gate._gating():
                return None
            if not gate._holders and not gate._waiters:
                gate._holders = 1
                waiter = None
            else:
                waiter = _Waiter(loop.create_future())
                gate._waiters.append(waiter)

        while True:
            if waiter is not None:
                await self._wait_for_turn(waiter, deadline)
                if waiter.state == _PASS:
                    return None
                waiter = None

            # This request owns the gate. Keep the gap after the previous one,
            # and never send once the deadline has passed: the loop may resume
            # this request well after the sleep it asked for.
            with _LOCK:
                gate = self._live()
                now = time.monotonic()
                if now >= deadline:
                    gate._release_locked(sent=False)
                    raise TimeoutError
                if gate._holders > 1:
                    # A merge has joined this gate to another that also has
                    # a request holding it. Wait behind that one, at the
                    # front of the queue, so only one is ever sent.
                    gate._holders -= 1
                    waiter = _Waiter(loop.create_future())
                    gate._waiters.appendleft(waiter)
                    continue
                delay = gate._next_start - now
                if delay <= 0:
                    return Lease(self)
                if now + delay >= deadline:
                    gate._release_locked(sent=False)
                    raise TimeoutError
            try:
                await asyncio.sleep(delay)
            except BaseException:
                self._release(sent=False)
                raise

    async def _wait_for_turn(self, waiter: _Waiter, deadline: float) -> None:
        """Wait until a queued request is handed the gate or let pass.

        Raises:
            TimeoutError: If the deadline passes first. The waiter leaves the
                queue, or passes the gate on if it was handed it meanwhile.
        """
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            # Not asyncio.wait_for(): on Python 3.11 it returns the future's
            # result, dropping the cancellation, when the future completes
            # in the same loop turn as the task is cancelled.
            async with asyncio.timeout(remaining):
                await waiter.future
        except BaseException:
            with _LOCK:
                # A merge may have moved the waiter to another gate.
                gate = self._live()
                if waiter.state == _OWNER:
                    # Handed the gate just as it gave up: pass it on.
                    gate._release_locked(sent=False)
                elif waiter.state == _WAITING:
                    gate._waiters.remove(waiter)
                waiter.state = _GONE
            raise

    def _release(self, *, sent: bool) -> None:
        with _LOCK:
            self._live()._release_locked(sent=sent)

    def _release_locked(self, *, sent: bool) -> None:
        if sent:
            self._next_start = max(
                self._next_start, time.monotonic() + SERIALIZED_REQUEST_GAP
            )
        # Every lease and every waiter handed the gate is counted in
        # _holders, and a lease releases at most once.
        self._holders -= 1
        self._hand_off_locked()

    def _hand_off_locked(self) -> None:
        """Give the gate to the next live waiter, or release every waiter."""
        # Only waiting requests are ever in the queue: one that gives up
        # removes itself, and one handed the gate or released leaves it here.
        if not self._gating():
            while self._waiters:
                waiter = self._waiters.popleft()
                waiter.state = _PASS
                _wake(waiter)
            return
        if self._holders:
            return
        while self._waiters:
            waiter = self._waiters.popleft()
            waiter.state = _OWNER
            if _wake(waiter):
                self._holders = 1
                return
            # Its loop has closed, so it can never run: try the next one.
            waiter.state = _GONE

    def _merge_into_locked(self, target: DeviceGate) -> None:
        """Move this gate's state into ``target`` and forward to it."""
        # What the stand-in learned fills in what the target does not know.
        if target._observed is None:
            target._observed = self._observed
        if target._hint is None:
            target._hint = self._hint
        # Requests in flight on either gate hold the merged one, so nothing
        # new is sent until all of them complete.
        target._holders += self._holders
        target._next_start = max(target._next_start, self._next_start)
        target._waiters.extend(self._waiters)
        self._waiters.clear()
        self._holders = 0
        self._merged_into = target
        target._hand_off_locked()

    def _set_observed(self, value: bool) -> None:
        with _LOCK:
            gate = self._live()
            previous = gate.serialized
            if gate._hint is not None and gate._hint != value:
                _LOGGER.warning(
                    {
                        "class": "DeviceGate",
                        "method": "observe",
                        "action": "hint_overridden",
                        "values": {
                            "device": gate._name,
                            "hint": gate._hint,
                            "observed": value,
                        },
                    }
                )
            gate._observed = value
            if previous != value:
                _LOGGER.debug(
                    {
                        "class": "DeviceGate",
                        "method": "observe",
                        "action": "verdict",
                        "values": {"device": gate._name, "serialized": value},
                    }
                )
            gate._hand_off_locked()

    def _set_hint(self, value: bool | None) -> None:
        with _LOCK:
            gate = self._live()
            if (
                value is not None
                and gate._observed is not None
                and gate._observed != value
            ):
                _LOGGER.warning(
                    {
                        "class": "DeviceGate",
                        "method": "hint",
                        "action": "hint_ignored",
                        "values": {
                            "device": gate._name,
                            "hint": value,
                            "observed": gate._observed,
                        },
                    }
                )
            gate._hint = value
            gate._hand_off_locked()


class Lease:
    """A held turn on a serialized device's gate."""

    __slots__ = ("_gate",)

    def __init__(self, gate: DeviceGate) -> None:
        self._gate: DeviceGate | None = gate

    def release(self, *, sent: bool = True) -> None:
        """Hand the device to the next request. Safe to call more than once.

        Args:
            sent: Whether the request went on the wire. Only a sent request
                starts a new ``SERIALIZED_REQUEST_GAP``.
        """
        gate, self._gate = self._gate, None
        if gate is not None:
            gate._release(sent=sent)


# The process-wide registry. Gates keyed by serial; address-keyed gates for
# connections opened without one; address -> serial aliases.
_by_serial: dict[str, DeviceGate] = {}
_by_address: dict[EndpointKey, DeviceGate] = {}
_aliases: dict[EndpointKey, str] = {}


def _real_serial(serial: str | None) -> str | None:
    if serial is None or serial == _PLACEHOLDER_SERIAL:
        return None
    return serial


def _serial_gate_locked(serial: str, address: EndpointKey | None) -> DeviceGate:
    gate = _by_serial.get(serial)
    if gate is None:
        gate = DeviceGate(serial)
        _by_serial[serial] = gate
    if address is not None:
        _aliases[address] = serial
        stand_in = _by_address.pop(address, None)
        if stand_in is not None:
            # One queue per device: requests holding or waiting on the
            # stand-in move to the serial's gate, which they share with
            # every request made through the serial from now on.
            stand_in._merge_into_locked(gate)
    return gate


def gate_for(serial: str | None, address: EndpointKey | None) -> DeviceGate:
    """Return the gate for a device.

    Args:
        serial: The device's serial, or None / the all-zero placeholder for a
            connection opened by address alone.
        address: The endpoint the connection sends to. Recorded as pointing
            to the serial when both are given.

    Returns:
        The device's gate, shared by every connection to it.
    """
    real = _real_serial(serial)
    with _LOCK:
        if real is not None:
            return _serial_gate_locked(real, address)
        if address is None:
            raise ValueError("a gate needs a serial or an address")
        aliased = _aliases.get(address)
        if aliased is not None:
            return _serial_gate_locked(aliased, None)
        gate = _by_address.get(address)
        if gate is None:
            gate = DeviceGate(f"{address[0]}:{address[1]}")
            _by_address[address] = gate
        return gate


def learn_serial(address: EndpointKey, serial: str) -> None:
    """Record that ``address`` belongs to ``serial``, from a reply."""
    real = _real_serial(serial)
    if real is None:
        return
    with _LOCK:
        _serial_gate_locked(real, address)


def observe_host_firmware(
    serial: str | None, address: EndpointKey | None, version_major: int
) -> None:
    """Record a device's host firmware major version from a reply."""
    gate_for(serial, address)._set_observed(is_serialized_firmware(version_major))


def set_hint(serial: str, value: bool | None) -> None:
    """Set a caller's hint for a device: True, False, or None to clear it."""
    gate_for(serial, None)._set_hint(value)


def serialized(serial: str) -> bool | None:
    """The effective verdict for a device, without creating a gate."""
    real = _real_serial(serial)
    if real is None:
        return None
    with _LOCK:
        gate = _by_serial.get(real)
    return None if gate is None else gate.serialized


def _reset() -> None:
    """Forget every gate. For tests only."""
    with _LOCK:
        _by_serial.clear()
        _by_address.clear()
        _aliases.clear()
