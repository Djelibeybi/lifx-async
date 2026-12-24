"""Connection management for LIFX devices."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast, overload

if TYPE_CHECKING:
    from typing import Self

from lifx.const import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_REQUEST_TIMEOUT,
    LIFX_UDP_PORT,
    REQUEST_RETRANSMIT_GAPS,
)
from lifx.exceptions import (
    LifxConnectionError,
    LifxNetworkError,
    LifxProtocolError,
    LifxTimeoutError,
    LifxUnsupportedCommandError,
)
from lifx.network import device_gate
from lifx.network.address import (
    SocketAddress,
    family_for_sockaddr,
    sockaddr_for,
    validate_address,
    wildcard_for,
)
from lifx.network.message import create_message, parse_message
from lifx.network.transport import PeerInfo, UdpTransport
from lifx.network.utils import allocate_source
from lifx.protocol.base import (
    CapabilityGetPacket,
    GetPacket,
    Packet,
    RequestPacket,
    SetPacket,
)
from lifx.protocol.header import LifxHeader
from lifx.protocol.models import Serial
from lifx.protocol.packets import Device, get_packet_class

_LOGGER = logging.getLogger(__name__)


def monotonic_now() -> float:
    """Return the clock that stamps ``DeviceConnection.last_response_at``.

    A module-level function so a test, or a watcher with an injected clock,
    can substitute one source of time for every connection.
    """
    return time.monotonic()


#: Canonical identity of a UDP endpoint: unscoped host, port, IPv6 scope id.
_EndpointKey = tuple[str, int, int]

#: How many previous endpoints a connection remembers for stale-reply
#: rejection. Bounded so a device that flaps between addresses cannot grow it.
_MAX_RETIRED_ENDPOINTS = 16


def _endpoint_key(address: SocketAddress) -> _EndpointKey:
    """Return the canonical, comparable identity of a socket address.

    Accepts both a validated sockaddr and the raw ``recvfrom`` address, whose
    IPv6 host may still carry a ``%zone`` suffix.
    """
    host = address[0].partition("%")[0].lower()
    scope_id = address[3] if len(address) == 4 else 0
    return host, address[1], scope_id


# Type variable for packet types
T = TypeVar("T")
_ResponseT = TypeVar("_ResponseT", bound=Packet)

# Constants for retry logic
_STATE_UNHANDLED_PKT_TYPE: int = 223  # Device.StateUnhandled packet type
_STATE_HOST_FIRMWARE_PKT_TYPE: int = Device.StateHostFirmware.PKT_TYPE
# Idle timeout for multi-response streaming: stop streaming if no responses
# arrive for this long after the first response. Read at runtime (not a
# def-time default) inside the helper so tests can patch it for fast
# idle-exit coverage.
_STREAM_IDLE_TIMEOUT: float = 2.0
_SEQUENCE_COUNT: int = 256  # Values in the header's uint8 sequence field
_RECEIVER_SHUTDOWN_TIMEOUT: float = (
    2.0  # How long to wait for the receiver to shutdown gracefully
)
_RECEIVER_POLL_TIMEOUT: float = 0.1  # How often the background receiver will sleep

# Private request-observation seam. No public export: a test attaches a
# callback to the current task before issuing a request (see
# tests/conftest.py), and each thin request wrapper below reads
# that selection ONCE and passes it explicitly into _transmit_and_listen()
# rather than the retry loop reading ambient state itself. The callback
# receives (category, sequence, timestamp_ns, thread_connection) -- bounded
# categories, integer monotonic-clock timestamps and a value-only transport
# flag, never identity, packet content or exception text.
_RequestObserver = Callable[[str, int | None, int, bool | None], None]
_REQUEST_OBSERVER_TASK_ATTRIBUTE = "_lifx_request_observer"


def _current_request_observer() -> _RequestObserver | None:
    """Return the test observation callback attached to the current task.

    ``None`` on every ordinary call -- only a test that has explicitly
    attached itself via ``_capture_request_observations()`` in
    ``tests/conftest.py`` ever sees a non-``None`` return here.
    """
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return None
    return cast(
        "_RequestObserver | None",
        getattr(task, _REQUEST_OBSERVER_TASK_ATTRIBUTE, None),
    )


def _reply_types(request: Any, ack_required: bool) -> frozenset[int]:
    """Return the packet types that can answer a request.

    A device that does not support the request answers ``StateUnhandled``
    whatever was asked.
    """
    if ack_required:
        return frozenset({Device.Acknowledgement.PKT_TYPE, _STATE_UNHANDLED_PKT_TYPE})
    return frozenset(
        {request.STATE_TYPE, *request._other_reply_types, _STATE_UNHANDLED_PKT_TYPE}
    )


class _ConnectionClosed:
    """Queue sentinel waking requests invalidated by connection close."""


_CONNECTION_CLOSED = _ConnectionClosed()


class DeviceConnection:
    """Connection to a LIFX device.

    This class manages the UDP transport and request/response lifecycle for
    a single device. Connections are opened lazily on first request and
    remain open until explicitly closed.

    Features:

    - Lazy connection opening (no context manager required)
    - Async generator-based request/response streaming
    - Automatic retransmits on an escalating schedule within each request's
      timeout, listening for a reply throughout
    - Response correlation: a background receiver routes each reply to its request,
      so concurrent requests never mix
    - Automatic sequence number management

    Example:
        ```python
        conn = DeviceConnection(serial="d073d5123456", ip="192.168.1.100")

        # Connection opens automatically on first request
        state = await conn.request(packets.Light.GetColor())
        # state.label is already decoded to string
        # state.color is LightHsbk instance

        # Optionally close when done
        await conn.close()
        ```

    With context manager (recommended for cleanup):
        ```python
        async with DeviceConnection(...) as conn:
            state = await conn.request(packets.Light.GetColor())
        # Connection automatically closed on exit
        ```
    """

    def __init__(
        self,
        serial: str,
        ip: str,
        port: int = LIFX_UDP_PORT,
        max_retries: int | None = DEFAULT_MAX_RETRIES,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        """Initialize device connection.

        This is lightweight - doesn't actually create a connection.
        Connection is opened lazily on first request.

        Args:
            serial: Device serial number as 12-digit hex string (e.g., 'd073d5123456')
            ip: Device IP address
            port: Device UDP port (default LIFX_UDP_PORT)
            max_retries: Maximum number of retransmits within the timeout
                (default: None, no cap). With no cap the request keeps
                retransmitting on the gap schedule until the timeout, so a
                device that wakes late in the budget is still asked again.
                With a cap, total transmissions are at most max_retries + 1;
                after the cap is reached the request keeps listening for a
                reply until the timeout expires instead of failing early.
                0 sends once and never retransmits.
            timeout: Default timeout for requests in seconds (default: 16.0).
                The timeout is an overall limit on the whole request: all
                waiting -- transmissions, retransmit gaps, and the final
                listen window -- counts against it, so a request can never
                take materially longer than the timeout it was given.
        """
        # Normalise the serial so separator-formatted input (a form
        # Serial.from_string() accepts) logs and compares identically to the
        # 12-digit form a Device instance stores for the same hardware. Parsed
        # once: the protocol bytes below come from the same object rather than
        # a second from_string() call, so the two forms cannot drift apart.
        serial_obj = Serial.from_string(serial)
        # Correlation identity. Read it through the `serial` property unless
        # you specifically need the value responses are being keyed on right
        # now -- a serial learned mid-flight is visible on the property before
        # this field adopts it.
        self._serial = serial_obj.to_string()
        self.ip = ip
        self.port = port
        self._send_address: SocketAddress | None = None
        # Socket family the open transport is bound to. A move across address
        # families rebinds it on the next send (see _rebind_transport).
        self._transport_family: socket.AddressFamily | None = None
        # Incremented by every update_address() that changes the endpoint.
        self._address_epoch = 0
        # monotonic_now() at the last response that matched a pending request.
        self._last_response_at: float | None = None
        # Endpoints this device has moved away from, oldest first, bounded so
        # a flapping device cannot grow it. Responses from them are dropped.
        self._retired_endpoints: dict[_EndpointKey, None] = {}
        # Source of the datagram receive_packet() returned last, read by the
        # background receiver straight after that call (no await between).
        self._last_source: SocketAddress | None = None
        self.max_retries = max_retries
        self.timeout = timeout

        self._transport: UdpTransport | None = None
        self._opening_transport: UdpTransport | None = None
        self._is_open = False
        # Flag to prevent concurrent open() calls. Deliberately a plain bool
        # with a poll loop rather than asyncio.Lock: a Lock binds to the event
        # loop that first awaits it, which breaks connections that are closed
        # and reopened under a different loop (e.g. one connection shared
        # across per-test event loops).
        self._is_opening = False
        self._is_closing = False
        # A close increments this synchronously before its first await. Openers
        # capture the generation at entry and refuse to publish transport state
        # if any close began after they were requested. An integer is deliberately
        # loop-agnostic so a closed connection can reopen under another loop.
        self._state_generation = 0

        # Identity handed to the transport for its warning logs. Mutated in
        # place when discovery learns the real serial, so records emitted
        # after that name the device rather than the placeholder.
        self._peer = PeerInfo(serial=self._serial, ip=self.ip, port=self.port)

        # Pre-compute serial bytes for fast comparison in background receiver
        self._is_discovery = self._serial == "000000000000"
        if not self._is_discovery:
            self._target_bytes: bytes | None = serial_obj.to_protocol()
        else:
            self._target_bytes = None

        # Serial learned from a reply on a connection opened without one.
        # Reported by the `serial` property immediately; adopted as the
        # correlation identity only at the start of a later request, because
        # switching it while a request is registered under the placeholder
        # would orphan that request's keys (see _adopt_learned_serial).
        self._learned_serial: str | None = None

        # Pre-compute target bytes for send_packet() to avoid
        # re-parsing on every send
        if self._target_bytes is not None:
            self._send_target: bytes = self._target_bytes
        else:
            self._send_target: bytes = b"\x00" * 8

        # Device-reported transport, learned from correlated responses
        self._thread_connection: bool | None = None

        # Identity of the messages this connection sends: one source for its
        # whole life, and a sequence that counts up with every message. A
        # client that changes its source looks like a new client, and early
        # firmware drops the replies it still owes the previous one.
        self._source = allocate_source()
        self._next_sequence = 0

        # Background receiver task infrastructure
        # Key: (source, sequence, serial) → Queue of (header, payload) tuples
        self._pending_requests: dict[
            tuple[int, int, str],
            asyncio.Queue[tuple[LifxHeader, bytes] | _ConnectionClosed],
        ] = {}
        self._receiver_task: asyncio.Task[None] | None = None
        self._receiver_shutdown: asyncio.Event | None = None

    @property
    def thread_connection(self) -> bool | None:
        """The device's own report of whether replies travel over Thread.

        ``None`` until a correlated response has been observed. Set from
        ``LifxHeader.thread_connection`` (frame address byte 22, bit 3) only
        after source/sequence/serial validation succeeds, so stray traffic on
        the shared socket can never assert a transport for this device.

        A device's radio operates in either WiFi or Thread mode and cannot
        change without a firmware crossgrade, so this value is invariant for
        a given device once observed.
        """
        return self._thread_connection

    def _adopt_thread_connection(self, value: bool | None) -> None:
        """Carry a transport observation over from a discarded connection.

        Discovery probes a device on a short-lived connection and then builds
        the returned device with a fresh one. Without this the authoritative
        frame address report is lost and connectivity falls back to discovery
        metadata. An absent observation never erases one already made here.
        """
        if value is not None:
            self._thread_connection = value

    @property
    def last_response_at(self) -> float | None:
        """When this connection last received a correlated response.

        ``None`` until one arrives. The value comes from
        :func:`monotonic_now`. Only a response that matched a pending request
        counts: a stray, stale-epoch or unmatched datagram does not.
        """
        return self._last_response_at

    @property
    def address_epoch(self) -> int:
        """How many times this connection's endpoint has changed.

        Starts at 0 and increases by one for each :meth:`update_address` that
        moved the device. It is a counter for observers (a watcher can tell a
        move happened); it is not a correlation key.
        """
        return self._address_epoch

    def update_address(self, ip: str, port: int) -> bool:
        """Point this connection at a new endpoint without failing anything.

        This is the connection-level half of endpoint migration. It only
        rebinds *where packets go and who is believed*; it re-reads nothing
        and sends nothing. Callers that hold a device object should use
        :meth:`lifx.devices.base.Device.update_address`, which applies the
        same endpoint to the device's own ``ip`` and ``port`` too.

        On a change the address epoch increments, ``ip``/``port`` and the send
        address are replaced, and the endpoint just left is remembered so a
        late datagram from it is dropped (debug-logged as
        ``stale_epoch_response``) instead of being correlated. Requests in
        flight are not failed: each keeps listening and its next
        retransmission goes to the new endpoint. A move across address
        families (IPv4 to IPv6 or back) rebinds the socket on the next send.
        The observed transport report survives.

        Replies are dropped only when they come from an endpoint this
        connection has left; a reply from any other source is not rejected for
        its address. This is not a "current address only" rule: a connection
        that never moved keeps correlating on source, sequence and serial
        alone, as before.

        An IPv6 zone change counts as a move, because the zone selects the
        interface the packet leaves on.

        Args:
            ip: New device IP address (IPv4 or IPv6 literal, optionally zoned).
            port: New device UDP port.

        Returns:
            ``True`` if the endpoint changed, ``False`` if it was already
            current (a no-op that logs nothing).

        Raises:
            ValueError: If the address or port is not a usable device
                endpoint. The connection is left unchanged.
        """
        validate_address(ip)
        new_address = sockaddr_for((ip, port))
        try:
            old_address: SocketAddress | None = sockaddr_for((self.ip, self.port))
        except ValueError:
            # The connection was built around an endpoint that never resolved.
            old_address = None

        if new_address == old_address:
            return False

        if old_address is not None:
            old_key = _endpoint_key(old_address)
            self._retired_endpoints.pop(old_key, None)
            self._retired_endpoints[old_key] = None
        self._retired_endpoints.pop(_endpoint_key(new_address), None)
        while len(self._retired_endpoints) > _MAX_RETIRED_ENDPOINTS:
            del self._retired_endpoints[next(iter(self._retired_endpoints))]

        previous_ip, previous_port = self.ip, self.port
        self._address_epoch += 1
        self.ip = ip
        self.port = port
        self._peer.ip = ip
        self._peer.port = port
        if self._is_open:
            self._send_address = new_address

        _LOGGER.debug(
            {
                "class": "DeviceConnection",
                "method": "update_address",
                "action": "address_updated",
                "serial": self.serial,
                "epoch": self._address_epoch,
                "old_ip": previous_ip,
                "old_port": previous_port,
                "ip": ip,
                "port": port,
            }
        )
        return True

    def _is_retired_source(self, source: SocketAddress) -> bool:
        """Whether a datagram came from an endpoint this device has left."""
        return _endpoint_key(source) in self._retired_endpoints

    async def _rebind_transport(self, send_address: SocketAddress) -> None:
        """Replace the socket with one of the family ``send_address`` needs.

        A socket bound to the IPv4 wildcard cannot reach an IPv6 device and
        vice versa. The new socket is published before the old one closes, and
        the receiver re-reads ``self._transport`` on every poll, so in-flight
        requests simply keep listening and retransmit over the new socket.
        """
        family = family_for_sockaddr(send_address)
        replacement = UdpTransport(
            ip_address=wildcard_for(send_address[0]),
            port=0,
            broadcast=False,
            peer=self._peer,
        )
        await replacement.open()
        if not self._is_open or self._transport_family == family:
            # Closed meanwhile, or a concurrent sender already rebound.
            await replacement.close()
            return
        previous = self._transport
        assert previous is not None  # _is_open implies a published transport
        self._transport = replacement
        self._transport_family = family
        await previous.close()

    @property
    def serial(self) -> str:
        """Serial of the device this connection talks to.

        A connection opened without a serial (``000000000000``) reports the
        real one as soon as a reply carries it, which is what callers such as
        ``Device.from_ip()`` read straight after their first request. That is
        deliberately sooner than the connection adopts it as its *correlation*
        identity: see :meth:`_adopt_learned_serial`.
        """
        return self._learned_serial or self._serial

    async def __aenter__(self) -> Self:
        """Enter async context manager."""
        # Don't open connection here - it will open lazily on first request
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Exit async context manager and close connection."""
        await self.close()

    async def open(self) -> None:
        """Open connection to device.

        Opens the UDP transport for sending and receiving packets.
        Called automatically on first request if not already open.
        """
        generation = self._state_generation
        if self._is_open:
            return

        # Claim the opener role without an await between the check and write.
        # A waiter retries the decision after the current opener finishes: it
        # must never return success solely because a failed opener cleared the
        # flag. The poll remains loop-agnostic for connections reopened under
        # a different event loop.
        while True:
            if generation != self._state_generation:
                return
            if self._is_open:
                return
            if self._is_closing:
                while self._is_closing:
                    await asyncio.sleep(0.001)
                continue
            if not self._is_opening:
                self._is_opening = True
                break
            while self._is_opening:
                await asyncio.sleep(0.001)

        transport: UdpTransport | None = None
        try:
            # Double-check after setting flag
            if self._is_open:  # pragma: no cover
                return

            # Open transport, binding the wildcard that matches the device
            # address family: IPv6 for Thread devices, IPv4 otherwise. The
            # shared rule owns the choice, so this method makes no family
            # test of its own.
            try:
                local_ip = wildcard_for(self.ip)
                send_address = sockaddr_for((self.ip, self.port))
            except ValueError as error:
                raise LifxNetworkError(
                    f"Invalid destination {self.ip!r}: {error}"
                ) from error
            transport = UdpTransport(
                ip_address=local_ip, port=0, broadcast=False, peer=self._peer
            )
            self._opening_transport = transport
            await transport.open()

            if generation != self._state_generation:
                # close() synchronously takes ownership from
                # _opening_transport before its first await, so it also owns
                # closing this invalidated endpoint.
                return

            self._opening_transport = None
            self._transport = transport
            self._transport_family = family_for_sockaddr(send_address)
            # Re-read the endpoint: update_address() may have moved the device
            # while the socket was opening. A family mismatch is repaired on
            # the first send.
            self._send_address = sockaddr_for((self.ip, self.port))
            self._receiver_shutdown = asyncio.Event()
            self._is_open = True

            # Start background receiver task
            self._receiver_task = asyncio.create_task(self._background_receiver())

            _LOGGER.debug(
                {
                    "class": "DeviceConnection",
                    "method": "open",
                    "serial": self.serial,
                    "ip": self.ip,
                    "port": self.port,
                }
            )
        except BaseException:
            failed_transport = (
                transport if self._opening_transport is transport else None
            )
            self._opening_transport = None
            transport = None
            self._transport = None
            self._receiver_shutdown = None
            if failed_transport is not None:
                try:
                    await failed_transport.close()
                except BaseException as cleanup_error:
                    _LOGGER.debug(
                        {
                            "class": "DeviceConnection",
                            "method": "open",
                            "action": "failed_transport_cleanup_failed",
                            "serial": self.serial,
                            "ip": self.ip,
                            "port": self.port,
                            "error": str(cleanup_error),
                        }
                    )
            raise
        finally:
            self._is_opening = False

    async def close(self) -> None:
        """Close connection to device."""
        self._state_generation += 1
        self._invalidate_pending_requests()
        if not self._is_open:
            opening_transport, self._opening_transport = (
                self._opening_transport,
                None,
            )
            if opening_transport is not None:
                await opening_transport.close()
            return

        self._is_closing = True
        self._is_open = False
        transport = self._transport
        assert transport is not None  # _is_open implies a published transport
        receiver_task = self._receiver_task
        receiver_shutdown = self._receiver_shutdown
        assert receiver_shutdown is not None  # _is_open implies a shutdown signal
        cancelled: asyncio.CancelledError | None = None

        receiver_shutdown.set()

        async def _finish_cleanup() -> None:
            """Finish active-session teardown independently of caller cancellation."""
            try:
                if receiver_task:
                    try:
                        await asyncio.wait_for(
                            receiver_task, timeout=_RECEIVER_SHUTDOWN_TIMEOUT
                        )
                    except TimeoutError:
                        receiver_task.cancel()
                        try:
                            await receiver_task
                        except asyncio.CancelledError:
                            pass
            finally:
                await transport.close()

        cleanup_task = asyncio.create_task(_finish_cleanup())
        try:
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError as error:
                    if cancelled is None:
                        cancelled = error

            cleanup_task.result()

            _LOGGER.debug(
                {
                    "class": "DeviceConnection",
                    "method": "close",
                    "serial": self.serial,
                    "ip": self.ip,
                }
            )
        finally:
            self._transport = None
            self._receiver_task = None
            self._receiver_shutdown = None
            self._send_address = None
            self._is_closing = False

        if cancelled is not None:
            raise cancelled

    def _force_close(self) -> None:
        """Synchronously tear down connection resources during deadline cleanup."""
        self._state_generation += 1
        self._invalidate_pending_requests()
        self._is_open = False

        opening_transport, self._opening_transport = self._opening_transport, None
        transport, self._transport = self._transport, None
        receiver_task, self._receiver_task = self._receiver_task, None
        receiver_shutdown, self._receiver_shutdown = self._receiver_shutdown, None
        self._send_address = None

        if receiver_shutdown is not None:
            receiver_shutdown.set()
        if receiver_task is not None and not receiver_task.done():
            receiver_task.cancel()
        if opening_transport is not None:
            opening_transport._close_immediately()
        if transport is not None and transport is not opening_transport:
            transport._close_immediately()

    def _invalidate_pending_requests(self) -> None:
        """Wake and detach every request belonging to the closing session.

        A logical request registers one queue under every retransmission key,
        so queues are deduplicated before they are drained and signalled. The
        integer session generation supplies the loop-agnostic invalidation;
        the queue sentinel only wakes coroutines blocked in the active loop.
        """
        queues = {id(queue): queue for queue in self._pending_requests.values()}
        self._pending_requests.clear()

        for queue in queues.values():
            while not queue.empty():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:  # pragma: no cover - concurrent guard
                    break
            queue.put_nowait(_CONNECTION_CLOSED)

    def _is_alive(self) -> bool:
        """Report whether the machinery behind an open connection still works.

        ``_is_open`` records that :meth:`open` ran, not that the socket
        survived. A transport whose endpoint died clears its own references
        (see :meth:`UdpTransport._endpoint_lost`), and the background receiver
        exits once it can no longer read from it, so both are checked here.

        Ordinary request timeouts leave both intact: a sleeping or slow device
        must never cause the socket to be torn down and rebuilt.
        """
        if self._transport is None or not self._transport.is_open:
            return False
        receiver = self._receiver_task
        return receiver is None or not receiver.done()

    async def _ensure_open(self) -> None:
        """Ensure connection is open, opening it if necessary.

        Note: This relies on open() being idempotent. In rare race conditions,
        multiple concurrent calls might attempt to open, but open() checks
        _is_open at the start and returns early if already open.

        A connection that was opened but has since lost its transport is torn
        down first: open() early-returns while ``_is_open`` is True, so
        without this every later request would retransmit into a dead socket
        and time out at max_retries forever.

        Also the point at which a serial learned by an earlier request becomes
        the correlation identity -- the one moment where doing so is provably
        safe, since it runs before this request registers any key.
        """
        self._adopt_learned_serial()

        if self._is_open and not self._is_alive():
            _LOGGER.warning(
                {
                    "class": "DeviceConnection",
                    "method": "_ensure_open",
                    "action": "reopening_dead_connection",
                    "serial": self.serial,
                    "ip": self.ip,
                }
            )
            await self.close()

        if not self._is_open:
            await self.open()

    def _allocate_message_id(self) -> tuple[int, int]:
        """Return the source and sequence for the next message.

        The sequence is a uint8, so it wraps, skipping any number a request
        is still waiting on. If all 256 are waiting, the connection moves to
        a new source rather than let two requests share a reply; those
        already in flight keep the source they were sent with.

        Returns:
            Tuple of (source, sequence), unused by any request in flight
        """
        for _ in range(_SEQUENCE_COUNT):
            sequence = self._next_sequence
            self._next_sequence = (sequence + 1) % _SEQUENCE_COUNT
            key = (self._source, sequence, self._serial)
            if key not in self._pending_requests:
                return self._source, sequence

        self._source = allocate_source()
        self._next_sequence = 1
        return self._source, 0

    async def send_packet(
        self,
        packet: Any,
        source: int | None = None,
        sequence: int | None = None,
        ack_required: bool = False,
        res_required: bool = False,
    ) -> None:
        """Send a packet to the device.

        Args:
            packet: Packet dataclass instance
            source: Client source identifier (default: the connection's own,
                or a new one if only ``sequence`` is given)
            sequence: Sequence number (default: the connection's next)
            ack_required: Request acknowledgement
            res_required: Request response

        Raises:
            ConnectionError: If connection is not open or send fails
        """
        if not self._is_open or self._transport is None or self._send_address is None:
            raise LifxConnectionError("Connection not open")

        if family_for_sockaddr(self._send_address) != self._transport_family:
            await self._rebind_transport(self._send_address)
            # The rebind awaited: a close may have landed in the gap.
            if (
                not self._is_open
                or self._transport is None
                or self._send_address is None
            ):
                raise LifxConnectionError("Connection not open")

        if sequence is None:
            own_source, sequence = self._allocate_message_id()
            source = own_source if source is None else source
        elif source is None:
            # A sequence the caller chose may belong to a request in flight,
            # now or later, so it must not share the connection's source.
            source = allocate_source()

        message = create_message(
            packet=packet,
            source=source,
            sequence=sequence,
            target=self._send_target,
            ack_required=ack_required,
            res_required=res_required,
        )

        # Send to device
        await self._transport.send(message, self._send_address)

    async def receive_packet(self, timeout: float = 0.5) -> tuple[LifxHeader, bytes]:
        """Receive a packet from the device.

        Note:
            This method does not validate the source IP address. Validation is instead
            performed using the LIFX protocol's built-in target field (serial number)
            and sequence number matching in request_stream() and request_ack_stream().
            This approach is more reliable in complex network configurations (NAT,
            multiple interfaces, bridges, etc.) while maintaining security through
            proper protocol-level validation.

        Args:
            timeout: Timeout in seconds

        Returns:
            Tuple of (header, payload)

        Raises:
            ConnectionError: If connection is not open
            TimeoutError: If no response within timeout
        """
        if not self._is_open or self._transport is None:
            raise LifxConnectionError("Connection not open")

        # Receive message - source address not validated here
        # Validation occurs via target field and sequence number matching
        data, addr = await self._transport.receive(timeout=timeout)
        self._last_source = addr

        # Parse and return message
        return parse_message(data)

    async def _background_receiver(self) -> None:
        """Background task to receive and route packets.

        Continuously receives packets and routes them to waiting requests
        by correlation key (source, sequence, serial). Unmatched responses
        are logged and discarded.

        The timeout in receive_packet() does NOT add latency to packet handling
        because packets are queued immediately by the UDP protocol's
        datagram_received() callback. The timeout is only for checking the
        shutdown flag.
        """
        while self._receiver_shutdown is None or not self._receiver_shutdown.is_set():
            try:
                # Poll with timeout to allow periodic shutdown checks
                # Note: This timeout does NOT delay packet handling!
                # Packets are queued immediately when they arrive.
                self._last_source = None
                header, payload = await self.receive_packet(
                    timeout=_RECEIVER_POLL_TIMEOUT
                )
                source = self._last_source
                if source is not None and self._is_retired_source(source):
                    _LOGGER.debug(
                        {
                            "class": "DeviceConnection",
                            "method": "_background_receiver",
                            "action": "stale_epoch_response",
                            "serial": self.serial,
                            "epoch": self._address_epoch,
                            "source_ip": source[0],
                            "source_port": source[1],
                        }
                    )
                    continue

                # Compute correlation key (includes serial for defense-in-depth)
                # For discovery connections, always use "000000000000" for correlation
                # regardless of response serial
                if self._is_discovery:
                    serial = "000000000000"
                else:
                    # Compare target bytes directly to avoid string conversion
                    if (
                        self._target_bytes is not None
                        and header.target == self._target_bytes
                    ):
                        serial = self._serial
                    else:
                        serial = Serial.from_protocol(header.target).to_string()
                key = (header.source, header.sequence, serial)

                # Route to waiting request
                if key in self._pending_requests:
                    self._last_response_at = monotonic_now()
                    queue = self._pending_requests[key]
                    try:
                        # Put in queue for request coroutine to consume
                        queue.put_nowait((header, payload))
                    except asyncio.QueueFull:
                        _LOGGER.warning(
                            {
                                "class": "DeviceConnection",
                                "method": "_background_receiver",
                                "action": "queue_full",
                                "source": header.source,
                                "sequence": header.sequence,
                                "serial": serial,
                            }
                        )
                else:
                    # Unmatched response - log and discard
                    _LOGGER.debug(
                        {
                            "class": "DeviceConnection",
                            "method": "_background_receiver",
                            "action": "unmatched_response",
                            "source": header.source,
                            "sequence": header.sequence,
                            "serial": serial,
                            "pkt_type": header.pkt_type,
                        }
                    )

            except LifxTimeoutError:
                # No packet available, continue loop (allows shutdown check)
                continue

            except LifxProtocolError as e:
                # One unparsable datagram, not a dead socket. The socket
                # accepts traffic from any host, so a stray or truncated
                # packet from an unrelated sender would otherwise fall
                # through to the catch-all below and break the loop, killing
                # the receiver for the whole connection and stranding every
                # in-flight request until its timeout expires.
                _LOGGER.debug(
                    {
                        "class": "DeviceConnection",
                        "method": "_background_receiver",
                        "action": "malformed_packet",
                        "serial": self.serial,
                        "ip": self.ip,
                        "error": str(e),
                    }
                )
                continue

            except (LifxConnectionError, LifxNetworkError) as e:
                # The transport died underneath us: it reports itself closed
                # while this connection still believes it is open. Stop
                # reading; the next request rebuilds the connection via
                # _ensure_open(). Genuine read failures on a live transport
                # fall through to the generic handler below.
                if self._transport is not None and self._transport.is_open:
                    _LOGGER.error(
                        {
                            "class": "DeviceConnection",
                            "method": "_background_receiver",
                            "action": "error",
                            "error": str(e),
                        },
                        exc_info=True,
                    )
                elif self._is_open:
                    _LOGGER.warning(
                        {
                            "class": "DeviceConnection",
                            "method": "_background_receiver",
                            "action": "transport_lost",
                            "serial": self.serial,
                            "ip": self.ip,
                        }
                    )
                break

            except Exception as e:
                if self._is_open:
                    _LOGGER.error(
                        {
                            "class": "DeviceConnection",
                            "method": "_background_receiver",
                            "action": "error",
                            "error": str(e),
                        },
                        exc_info=True,
                    )
                break

    def _note_learned_serial(self, header: LifxHeader) -> None:
        """Record the real serial of a connection opened without one.

        Only the peer record is updated immediately: it feeds the transport's
        warning logs and is not part of any correlation key, so naming the
        device early is free. Everything that *is* correlation state
        (:attr:`serial`, :attr:`_is_discovery`, the target bytes) is deferred
        to :meth:`_adopt_learned_serial`.

        Args:
            header: Response header carrying the device's own serial.
        """
        # First reply wins. A connection opened without a serial can still be
        # answered by several devices (a broadcast-target request), and the
        # pre-deferral code adopted the first response's serial and stopped
        # looking; keeping that avoids the identity drifting to whichever
        # device happened to answer last.
        if not self._is_discovery or self._learned_serial is not None:
            return

        serial = Serial(value=header.target_serial).to_string()
        if serial == self._serial or serial == "000000000000":
            return

        self._learned_serial = serial
        # Shared by reference with the transport, so transport warnings
        # emitted from here on name the device rather than the placeholder.
        self._peer.serial = serial
        # From now on this address shares the serial's request gate.
        device_gate.learn_serial(self._gate_address(), serial)

    def _adopt_learned_serial(self) -> None:
        """Switch the connection's correlation identity to the learned serial.

        ``_background_receiver`` keys responses on the connection's current
        serial, while an in-flight request registered its keys under the
        serial in force when it was sent. Adopting a new serial mid-request
        would therefore orphan those keys and silently drop every response
        after the first, so this runs only once no request is registered --
        in practice at the start of the next request, via
        :meth:`_ensure_open`. Until then the connection keeps correlating on
        the ``000000000000`` placeholder, which is what any request still
        running was registered under; the :attr:`serial` property already
        reports the learned value, so nothing user-facing waits for this.
        """
        if self._learned_serial is None or self._pending_requests:
            return

        serial, self._learned_serial = self._learned_serial, None
        self._serial = serial
        self._is_discovery = False
        self._target_bytes = Serial.from_string(serial).to_protocol()
        self._send_target = self._target_bytes

    def _gate_address(self) -> _EndpointKey:
        """The endpoint this connection sends to, as a request-gate key."""
        if self._send_address is not None:
            return _endpoint_key(self._send_address)
        return self.ip.partition("%")[0].lower(), self.port, 0

    def _observe_host_firmware(self, header: LifxHeader, payload: bytes) -> None:
        """Feed a StateHostFirmware reply's major version to the device's gate.

        Any connection to a device can teach every other connection to it
        whether the device is serialized (ADR 0003).
        """
        try:
            state = cast(
                "Device.StateHostFirmware", Device.StateHostFirmware.unpack(payload)
            )
        except Exception:
            # A malformed reply teaches nothing; request_stream() reports it.
            return
        device_gate.observe_host_firmware(
            Serial(value=header.target_serial).to_string(),
            self._gate_address(),
            state.version_major,
        )

    async def _transmit_and_listen(
        self,
        request: Any,
        timeout: float | None,
        max_retries: int | None,
        *,
        ack_required: bool,
        res_required: bool,
        timeout_noun: str,
        observer: _RequestObserver | None = None,
    ) -> AsyncGenerator[tuple[LifxHeader, bytes], None]:
        """Shared wall-deadline retransmit-while-listening engine.

        Both request paths (GET-style multi-response streaming and
        SET-style single-ACK) delegate here. Owns the shared response queue,
        the escalating retransmit schedule, the single monotonic wall
        deadline, correlation-key lifecycle, and response validation. The two
        thin wrappers
        (``_request_stream_impl``/``_request_ack_stream_impl``) only add
        their distinct semantics (multi-response idle streaming vs single
        ACK + StateUnhandled handling).

        Schedule: one send at t=0, then retransmits at cumulative offsets
        from ``REQUEST_RETRANSMIT_GAPS`` (read as a module attribute at
        runtime so tests can patch it), repeating the final gap once the
        schedule is exhausted. Retransmits stop the moment a response is
        yielded -- never after (avoids duplicating multi-response sets).

        Deadline: ``timeout`` is a hard deadline computed once from
        ``time.monotonic()``. Every wait folds the deadline, the next
        retransmit time, and (once streaming) the idle window into a
        single ``asyncio.wait_for`` call -- there is no blind
        ``asyncio.sleep()`` anywhere in this loop.

        ``max_retries`` interaction rule: ``None`` (the default) sets no
        count cap, so retransmits continue on the final gap until the
        deadline. An integer caps the number of *retransmits* after the
        initial send (total transmissions at most ``max_retries + 1``). The
        deadline caps *time*. Whichever binds first wins -- after the
        retransmit cap is reached the request keeps listening until the
        deadline rather than failing early.

        Correlation contract: the connection's source, a fresh sequence per
        transmission (``_allocate_message_id``), all transmissions share ONE
        response queue and are tracked in ``correlation_keys`` so a reply to any
        issued sequence completes the request. All keys are popped
        together in ``finally``; late replies that arrive after cleanup
        fail the ``_pending_requests`` lookup in ``_background_receiver``
        and are silently discarded at DEBUG.

        Args:
            request: Request packet to send
            timeout: Overall time budget for the whole request
            max_retries: Maximum retransmits within the timeout
            ack_required: Value of the ACK-required header flag to send
            res_required: Value of the response-required header flag to send
            timeout_noun: Noun used in the timeout message ("response" or
                "acknowledgement")
            observer: Private repository measurement callback, selected once
                by the calling thin wrapper via
                ``_current_request_observer()`` (Phase 14 THREAD-02). ``None``
                on every ordinary call -- this parameter carries no public
                meaning and must never be exposed on ``request()``/
                ``request_stream()``.

        Yields:
            Tuple of (LifxHeader, payload bytes) for each accepted response

        Raises:
            LifxConnectionError: If connection is not open
            LifxProtocolError: If response correlation validation fails
            LifxTimeoutError: If no response is accepted before the deadline
        """
        # Traceability: schedule RETRY-01/D3-01; listen-while-waiting
        # RETRY-02/D3-02; wall-clock budget RETRY-03/D3-03; shared-queue
        # correlation RETRY-04/D3-04; max_retries interaction rule D3-05.
        if not self._is_open or self._transport is None:
            raise LifxConnectionError("Connection not open")  # pragma: no cover
        session_generation = self._state_generation

        def ensure_current_session() -> None:
            """Reject work retained from a connection that has since closed."""
            if session_generation != self._state_generation or not self._is_open:
                raise LifxConnectionError("Connection closed during request")

        if timeout is None:
            timeout = self.timeout  # pragma: no cover

        # None here means "use the connection's setting", which may itself
        # be None: no retransmit cap
        if max_retries is None:
            max_retries = self.max_retries

        reply_types = _reply_types(request, ack_required)

        # Create ONE shared queue for ALL transmissions of this request.
        # Responses from any transmission can satisfy the request (D3-04).
        response_queue: asyncio.Queue[tuple[LifxHeader, bytes] | _ConnectionClosed] = (
            asyncio.Queue(maxsize=100)
        )

        # Every key this request is registered under, for validation and
        # cleanup
        correlation_keys: set[tuple[int, int, str]] = set()

        # Photons-shaped retransmit schedule. Read the module attribute at
        # runtime (not a def-time default) so tests can patch
        # lifx.network.connection.REQUEST_RETRANSMIT_GAPS for fast schedules.
        gaps = iter(REQUEST_RETRANSMIT_GAPS)
        last_gap = REQUEST_RETRANSMIT_GAPS[-1]

        start = time.monotonic()
        deadline = start + timeout
        has_yielded = False
        last_response_time = start
        tx_count = 0

        # Serialized devices (ADR 0003): wait for this device's turn before
        # the first send. The gate is shared by every connection to the
        # device. Waiting counts against the deadline, and a request whose
        # deadline passes here is never sent. A device known to be parallel
        # passes at once.
        try:
            lease = await device_gate.gate_for(
                self.serial, self._gate_address()
            ).acquire(deadline)
        except TimeoutError:
            raise LifxTimeoutError(
                f"No {timeout_noun} to {type(request).__name__} from {self.ip}: "
                "the deadline passed while earlier requests to this "
                "serialized device were in flight"
            ) from None

        # Observer-only metadata clock (D-07/D-19): time.monotonic_ns() is
        # sampled purely for the private measurement callback above and
        # never feeds scheduling, deadline arithmetic or retransmission
        # decisions -- those stay on the time.monotonic() float clock.
        logical_start_ns = time.monotonic_ns()
        if observer is not None:
            observer("logical_start", None, logical_start_ns, None)

        try:
            # First transmission, key registered BEFORE send so a response
            # cannot arrive before its key exists.
            ensure_current_session()
            source, sequence = self._allocate_message_id()
            key = (source, sequence, self._serial)
            self._pending_requests[key] = response_queue
            correlation_keys.add(key)
            try:
                await self.send_packet(
                    request,
                    source=source,
                    sequence=sequence,
                    ack_required=ack_required,
                    res_required=res_required,
                )
            except Exception:
                if observer is not None:
                    observer("send_error", sequence, time.monotonic_ns(), None)
                raise
            if observer is not None:
                observer("sent", sequence, time.monotonic_ns(), None)
            ensure_current_session()
            tx_count = 1
            next_tx_at: float | None = (
                time.monotonic() + next(gaps, last_gap)
                if max_retries is None or max_retries > 0
                else None
            )

            while True:
                ensure_current_session()
                now = time.monotonic()

                # Wall-time budget (RETRY-03): the only exit that can raise.
                if now >= deadline:
                    if has_yielded:
                        return
                    if observer is not None:
                        observer("timeout", None, time.monotonic_ns(), None)
                    break

                # Idle-streaming exit (only meaningful after the first
                # yield; multi-response stream semantics unchanged).
                if has_yielded:
                    idle_elapsed = now - last_response_time
                    if idle_elapsed >= _STREAM_IDLE_TIMEOUT:
                        _LOGGER.debug(
                            {
                                "class": "DeviceConnection",
                                "method": "_transmit_and_listen",
                                "action": "idle_timeout",
                                "idle_elapsed": idle_elapsed,
                                "responses_received": True,
                            }
                        )
                        return

                # Retransmit due? Never after the first response has been
                # yielded -- retransmitting mid-stream would duplicate a
                # whole multi-response set.
                if next_tx_at is not None and not has_yielded and now >= next_tx_at:
                    ensure_current_session()
                    source, sequence = self._allocate_message_id()
                    key = (source, sequence, self._serial)
                    self._pending_requests[key] = response_queue  # SAME queue
                    correlation_keys.add(key)
                    try:
                        await self.send_packet(
                            request,
                            source=source,
                            sequence=sequence,
                            ack_required=ack_required,
                            res_required=res_required,
                        )
                    except Exception:
                        if observer is not None:
                            observer("send_error", sequence, time.monotonic_ns(), None)
                        raise
                    if observer is not None:
                        observer("sent", sequence, time.monotonic_ns(), None)
                    ensure_current_session()
                    tx_count += 1
                    next_tx_at = (
                        time.monotonic() + next(gaps, last_gap)
                        if max_retries is None or tx_count <= max_retries
                        else None
                    )
                    _LOGGER.debug(
                        {
                            "class": "DeviceConnection",
                            "method": "_transmit_and_listen",
                            "action": "retransmit_sent",
                            "sequence": sequence,
                        }
                    )
                    continue  # re-read monotonic time before computing wait

                # Fold every bound into ONE queue-get timeout (RETRY-02):
                # this replaces the jitter sleep where arrived responses
                # sat unread.
                wait = deadline - now
                if next_tx_at is not None and not has_yielded:
                    wait = min(wait, next_tx_at - now)
                if has_yielded:
                    wait = min(wait, _STREAM_IDLE_TIMEOUT - (now - last_response_time))

                try:
                    response = await asyncio.wait_for(
                        response_queue.get(), timeout=wait
                    )
                except TimeoutError:
                    continue  # slice ended -- loop top decides why

                # Sampled immediately after the queue get returns, before any
                # validation below. This deliberately includes background-
                # receiver queueing and event-loop wake latency; it becomes
                # accepted_ns unchanged (not resampled) if validation passes,
                # so accepted_ns excludes the validation work itself
                # (D-07/D-19).
                dequeued_ns = time.monotonic_ns()

                if isinstance(response, _ConnectionClosed):
                    raise LifxConnectionError("Connection closed during request")
                ensure_current_session()
                header, payload = response

                # Validate correlation (defense in depth)
                # For discovery connections, skip serial validation
                if not self._is_discovery:
                    if (
                        self._target_bytes is not None
                        and header.target != self._target_bytes
                    ):
                        response_serial = Serial.from_protocol(
                            header.target
                        ).to_string()
                        raise LifxProtocolError(
                            f"Response serial mismatch: "
                            f"expected {self.serial}, got {response_serial}"
                        )

                # Validate source and sequence are from one of our
                # transmissions (any of them)
                reply_key = (header.source, header.sequence, self._serial)
                if reply_key not in correlation_keys:
                    raise LifxProtocolError(
                        f"Response does not match this request: got source "
                        f"{header.source}, sequence {header.sequence}"
                    )

                # The sequence wraps, so a very late reply can carry a number
                # that has since been given to this request. Pass over a type
                # that cannot answer it and keep waiting for one that can.
                if header.pkt_type not in reply_types:
                    _LOGGER.debug(
                        {
                            "class": "DeviceConnection",
                            "method": "_transmit_and_listen",
                            "action": "unexpected_reply_type",
                            "request": type(request).__name__,
                            "pkt_type": header.pkt_type,
                            "serial": self.serial,
                        }
                    )
                    continue

                # Record the device's own transport report. Taken here,
                # after correlation validation, so only a response this
                # connection owns can label its transport.
                self._thread_connection = header.thread_connection

                # Learn the serial of a connection opened without one. Done
                # here rather than in request_stream() so ACK-only traffic
                # (SET, Echo) names its device too: a connection driven purely
                # by SETs would otherwise log the placeholder forever.
                self._note_learned_serial(header)

                # Learn whether the device is serialized from any
                # StateHostFirmware reply, before the response is handed on,
                # so requests waiting on a parallel device go at once.
                if header.pkt_type == _STATE_HOST_FIRMWARE_PKT_TYPE:
                    self._observe_host_firmware(header, payload)

                if observer is not None:
                    observer(
                        "accepted",
                        header.sequence,
                        dequeued_ns,
                        header.thread_connection,
                    )

                # An acknowledged request is complete once it is answered, so
                # a serialized device goes to its next request now rather
                # than when this generator is closed.
                if ack_required and lease is not None:
                    lease.release()
                    lease = None

                # Yield response (can be from any transmission)
                has_yielded = True
                last_response_time = time.monotonic()
                yield header, payload

                # Continue loop to wait for more responses

        except asyncio.CancelledError:
            if observer is not None:
                observer("cancelled", None, time.monotonic_ns(), None)
            raise
        finally:
            if observer is not None:
                observer("cleanup", None, time.monotonic_ns(), None)
            # Cleanup: remove ALL correlation keys at once (D3-04 -- late
            # replies then hit _background_receiver's unmatched path, DEBUG
            # logged and silently discarded)
            for key in correlation_keys:
                if self._pending_requests.get(key) is response_queue:
                    self._pending_requests.pop(key, None)
            # Hand a serialized device to its next request. Only a request
            # that went on the wire starts the gap before the next send.
            if lease is not None:
                lease.release(sent=tx_count > 0)

        # Wall deadline expired without ever yielding a response. The
        # "timeout" observation was already emitted at the break point above
        # (before "cleanup", which is the more useful causal order).
        raise LifxTimeoutError(
            f"No {timeout_noun} to {type(request).__name__} from {self.ip} "
            f"after {tx_count} attempts"
        )

    async def _request_stream_impl(
        self,
        request: Any,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> AsyncGenerator[tuple[LifxHeader, bytes], None]:
        """Internal implementation of request_stream with retry logic.

        Thin wrapper around ``_transmit_and_listen`` for GET-style requests:
        multi-response streaming with ``res_required=True``. Kept as a
        separate async generator with this exact name and signature -- it
        is the mock seam patched by existing tests.

        Args:
            request: Request packet to send
            timeout: Overall timeout for all retry attempts
            max_retries: Maximum retries

        Yields:
            Tuple of (LifxHeader, payload bytes)

        Raises:
            LifxConnectionError: If connection is not open
            LifxProtocolError: If response correlation validation fails
            LifxTimeoutError: If no response after all retries
        """
        # Selected ONCE here (Phase 14 THREAD-02), not read inside the retry
        # loop -- see _current_request_observer().
        observer = _current_request_observer()
        # Closed explicitly, not left to garbage collection, so a caller that
        # stops early releases a serialized device's request gate at once.
        stream = self._transmit_and_listen(
            request,
            timeout,
            max_retries,
            ack_required=False,
            res_required=True,
            timeout_noun="response",
            observer=observer,
        )
        async with aclosing(stream):
            async for header, payload in stream:
                yield header, payload

    async def _request_ack_stream_impl(
        self,
        request: Any,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> AsyncGenerator[Literal[True], None]:
        """Internal implementation of request_ack_stream with retry logic.

        Thin wrapper around ``_transmit_and_listen`` for SET-style requests:
        a single acknowledgement with ``ack_required=True``. Kept as a
        separate async generator with this exact name and signature -- it
        is the mock seam patched by existing tests. StateUnhandled handling
        is ack-specific semantics and stays here (D3-06).

        Args:
            request: Request packet to send
            timeout: Overall timeout for all retry attempts
            max_retries: Maximum retries

        Yields:
            True for successful ACK

        Raises:
            LifxConnectionError: If connection is not open
            LifxUnsupportedCommandError: If device returned StateUnhandled
            LifxTimeoutError: If no ack after all retries
        """
        # The loop body always exits via `return` (ACK accepted) or a raised
        # exception (StateUnhandled, or the delegate raising
        # LifxTimeoutError before ever yielding); it never runs out of items
        # and falls through normally, so the loop's natural-exhaustion arc
        # is structurally unreachable -- pragma below suppresses that one
        # partial branch, not line coverage of the loop itself.
        # Selected ONCE here (Phase 14 THREAD-02), not read inside the retry
        # loop -- see _current_request_observer().
        observer = _current_request_observer()
        async for header, _payload in self._transmit_and_listen(  # pragma: no branch
            request,
            timeout,
            max_retries,
            ack_required=True,
            res_required=False,
            timeout_noun="acknowledgement",
            observer=observer,
        ):
            if header.pkt_type == _STATE_UNHANDLED_PKT_TYPE:
                raise LifxUnsupportedCommandError(
                    "Device does not support this command"
                )
            yield True
            return

    @property
    def is_open(self) -> bool:
        """Check if connection is open."""
        return self._is_open

    @overload
    def request_stream(
        self,
        packet: CapabilityGetPacket[_ResponseT],
        timeout: float | None = None,
    ) -> AsyncGenerator[_ResponseT | Device.StateUnhandled, None]: ...

    @overload
    def request_stream(
        self,
        packet: GetPacket[_ResponseT],
        timeout: float | None = None,
    ) -> AsyncGenerator[_ResponseT, None]: ...

    @overload
    def request_stream(
        self,
        packet: SetPacket,
        timeout: float | None = None,
    ) -> AsyncGenerator[Literal[True], None]: ...

    @overload
    def request_stream(
        self,
        packet: RequestPacket[_ResponseT],
        timeout: float | None = None,
    ) -> AsyncGenerator[_ResponseT, None]: ...

    async def request_stream(
        self,
        packet: Any,
        timeout: float | None = None,
    ) -> AsyncGenerator[Any, None]:
        """Send request and yield unpacked responses.

        This is an async generator that handles the complete request/response
        cycle including packet type detection, response unpacking, and label
        decoding. Connection is opened automatically if not already open.

        Single response (most common):
            async for response in conn.request_stream(GetLabel()):
                process(response)
                break  # Exit immediately

        Multiple responses:
            async for state in conn.request_stream(GetColorZones()):
                process(state)
                # Continues until timeout

        Args:
            packet: Packet instance to send
            timeout: Request timeout in seconds

        Yields:
            Unpacked response packet instances (including StateUnhandled if the
            device lacks the capability a CapabilityGetPacket asks about)
            For SET packets: yields True once the device acknowledges

            The yielded type follows the packet: a Get answered by ``R`` yields
            ``R``, a capability Get yields ``R | Device.StateUnhandled``, a Set
            yields ``Literal[True]`` and
            ``Device.EchoRequest`` yields ``Device.EchoResponse``.

        Raises:
            LifxUnsupportedCommandError: If the device answers a SET packet,
                or a Get other than a CapabilityGetPacket, with StateUnhandled
            LifxTimeoutError: If request times out
            LifxProtocolError: If response invalid
            LifxConnectionError: If connection fails

        Example:
            ```python
            # GET request yields unpacked packets
            async for state in conn.request_stream(packets.Light.GetColor()):
                color = HSBK.from_protocol(state.color)
                label = state.label  # Already decoded to string
                break

            # SET request yields True once acknowledged, and raises
            # LifxUnsupportedCommandError if the device returns StateUnhandled
            async for _ack in conn.request_stream(
                packets.Light.SetColor(color=hsbk, duration=1000)
            ):
                break

            # Multi-response GET - stream all responses
            async for state in conn.request_stream(
                packets.MultiZone.GetExtendedColorZones()
            ):
                # Process each zone state
                pass
            ```
        """
        # Ensure connection is open (lazy opening)
        await self._ensure_open()

        if timeout is None:
            timeout = self.timeout

        # Get packet metadata
        packet_kind = getattr(packet, "_packet_kind", "OTHER")

        if packet_kind == "GET":
            # Stream responses and unpack each. Closed explicitly so a caller
            # that stops early releases the device's request gate at once.
            stream = self._request_stream_impl(packet, timeout=timeout)
            async with aclosing(stream):
                async for header, payload in stream:
                    packet_class = get_packet_class(header.pkt_type)
                    if packet_class is None:
                        raise LifxProtocolError(
                            f"Unknown packet type {header.pkt_type} in response"
                        )

                    # Note: the serial of a connection opened without one is
                    # learned in _transmit_and_listen (every request path, not
                    # just GET) and adopted once no request is in flight.

                    # Unpack (labels are automatically decoded by Packet.unpack())
                    response_packet = packet_class.unpack(payload)

                    # Only a CapabilityGetPacket is typed to resolve to
                    # StateUnhandled; any other Get raises on it instead.
                    if isinstance(
                        response_packet, Device.StateUnhandled
                    ) and not isinstance(packet, CapabilityGetPacket):
                        raise LifxUnsupportedCommandError(
                            f"Device does not support {type(packet).__name__} "
                            f"(packet type {response_packet.unhandled_type})"
                        )

                    # Log the request/reply cycle (as_dict is costly — skip
                    # building it unless DEBUG logging is enabled)
                    if _LOGGER.isEnabledFor(logging.DEBUG):
                        _LOGGER.debug(
                            {
                                "class": "DeviceConnection",
                                "method": "request_stream",
                                "request": {
                                    "packet": type(packet).__name__,
                                    "values": packet.as_dict,
                                },
                                "reply": {
                                    "packet": type(response_packet).__name__,
                                    "values": response_packet.as_dict,
                                },
                                "serial": self.serial,
                                "ip": self.ip,
                            }
                        )

                    yield response_packet

        elif packet_kind == "SET":
            # Request acknowledgement
            ack_stream = self._request_ack_stream_impl(packet, timeout=timeout)
            async with aclosing(ack_stream):
                async for ack_result in ack_stream:
                    # Log the request/ack cycle
                    if _LOGGER.isEnabledFor(logging.DEBUG):
                        _LOGGER.debug(
                            {
                                "class": "DeviceConnection",
                                "method": "request_stream",
                                "request": {
                                    "packet": type(packet).__name__,
                                    "values": packet.as_dict,
                                },
                                "reply": {
                                    "packet": "Acknowledgement",
                                    "values": {},
                                },
                                "serial": self.serial,
                                "ip": self.ip,
                            }
                        )

                    yield ack_result
                    return

        else:
            # Handle special cases
            if hasattr(packet, "PKT_TYPE"):
                pkt_type = packet.PKT_TYPE
                # EchoRequest/EchoResponse (58/59)
                if pkt_type == 58:  # EchoRequest
                    async for header, payload in self._request_stream_impl(
                        packet, timeout=timeout
                    ):
                        if header.pkt_type == _STATE_UNHANDLED_PKT_TYPE:
                            raise LifxUnsupportedCommandError(
                                "Device does not support EchoRequest"
                            )
                        response_packet = Device.EchoResponse.unpack(payload)

                        # Log the request/reply cycle
                        if _LOGGER.isEnabledFor(logging.DEBUG):
                            _LOGGER.debug(
                                {
                                    "class": "DeviceConnection",
                                    "method": "request_stream",
                                    "request": {
                                        "packet": type(packet).__name__,
                                        "values": packet.as_dict,
                                    },
                                    "reply": {
                                        "packet": type(response_packet).__name__,
                                        "values": response_packet.as_dict,
                                    },
                                    "serial": self.serial,
                                    "ip": self.ip,
                                }
                            )

                        yield response_packet
                        return
                else:
                    raise LifxProtocolError(
                        f"Cannot auto-handle packet kind: {packet_kind}"
                    )
            else:
                raise LifxProtocolError(
                    f"Packet missing PKT_TYPE: {type(packet).__name__}"
                )

    @overload
    async def request(
        self, packet: CapabilityGetPacket[_ResponseT], timeout: float | None = None
    ) -> _ResponseT | Device.StateUnhandled: ...

    @overload
    async def request(
        self, packet: GetPacket[_ResponseT], timeout: float | None = None
    ) -> _ResponseT: ...

    @overload
    async def request(
        self, packet: SetPacket, timeout: float | None = None
    ) -> Literal[True]: ...

    @overload
    async def request(
        self, packet: RequestPacket[_ResponseT], timeout: float | None = None
    ) -> _ResponseT: ...

    async def request(self, packet: Any, timeout: float | None = None) -> Any:
        """Send request and get single response (convenience wrapper).

        This is a convenience method that returns the first response from
        request_stream(). It's equivalent to:
            await anext(conn.request_stream(packet))

        Most device operations use this method since they expect a single response.
        Connection is opened automatically if not already open.

        Args:
            packet: Packet instance to send
            timeout: Request timeout in seconds

        Returns:
            Single unpacked response packet (including StateUnhandled if the
            device lacks the capability a CapabilityGetPacket asks about)
            For SET packets: True once the device acknowledges

            The return type follows the packet: a Get answered by ``R`` returns
            ``R``, a capability Get returns ``R | Device.StateUnhandled``, a Set
            returns ``Literal[True]`` and
            ``Device.EchoRequest`` returns ``Device.EchoResponse``.

        Raises:
            LifxUnsupportedCommandError: If the device answers a SET packet,
                or a Get other than a CapabilityGetPacket, with StateUnhandled
            LifxTimeoutError: If no response within timeout
            LifxProtocolError: If response invalid
            LifxConnectionError: If connection fails

        Example:
            ```python
            # A capability GET returns StateColor | StateUnhandled, because a
            # device without color (a LIFX Switch) answers StateUnhandled
            state = await conn.request(packets.Light.GetColor())
            if isinstance(state, packets.Device.StateUnhandled):
                raise LifxUnsupportedCommandError()
            color = HSBK.from_protocol(state.color)
            label = state.label  # Already decoded to string

            # Any other GET returns its State packet
            power = await conn.request(packets.Light.GetPower())

            # SET request returns True once acknowledged, and raises
            # LifxUnsupportedCommandError if the device returns StateUnhandled
            await conn.request(packets.Light.SetColor(color=hsbk, duration=1000))
            ```
        """
        # Closed explicitly so a serialized device's request gate is released
        # as soon as the first response arrives.
        async with aclosing(self.request_stream(packet, timeout)) as stream:
            async for response in stream:
                return response
        raise LifxTimeoutError(f"No response to {type(packet).__name__} from {self.ip}")

    async def echo(self, payload: bytes) -> bytes:
        """Send an echo request and wait for the response carrying ``payload``.

        Uses the connection's normal retransmission. A response whose payload
        differs from the one sent is ignored rather than accepted.

        Args:
            payload: The 64-byte payload to echo

        Returns:
            The echoed payload

        Raises:
            LifxTimeoutError: If no matching response arrives before the deadline
            LifxConnectionError: If connection fails
        """
        await self._ensure_open()

        stream = self._request_stream_impl(
            Device.EchoRequest(payload=payload), timeout=self.timeout
        )
        async with aclosing(stream):
            async for _header, body in stream:
                if body == payload:
                    return body
        raise LifxTimeoutError(f"No matching echo response from {self.ip}")
