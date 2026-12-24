"""Tests for the source and sequence a connection puts on the wire.

The protocol gives a client one source for as long as it runs and a sequence
number to tell its messages apart. Early firmware takes the source seriously:
a new one looks like a new client and drops replies still owed to the last.
"""

from __future__ import annotations

import asyncio
import socket
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from lifx.exceptions import LifxTimeoutError, LifxUnsupportedCommandError
from lifx.network.connection import DeviceConnection
from lifx.protocol.header import LifxHeader
from lifx.protocol.packets import Device, MultiZone
from tests.conftest import HANG_GUARD_TIMEOUT, allow_parallel_requests

_SERIAL = "d073d5001234"
_STATE_POWER = b"\xff\xff"
_ACKNOWLEDGEMENT = 45


def _connection(**kwargs: Any) -> DeviceConnection:
    conn = DeviceConnection(serial=_SERIAL, ip="127.0.0.1", port=56799, **kwargs)
    allow_parallel_requests(conn)
    return conn


class _Wire:
    """Stands in for the transport's send, recording each message's identity."""

    def __init__(self, conn: DeviceConnection, *, answer: bool) -> None:
        self.sent: list[tuple[int, int]] = []
        self._conn = conn
        self._answer = answer

    async def send(self, message: bytes, _address: Any) -> None:
        header = LifxHeader.unpack(message[:36])
        self.sent.append((header.source, header.sequence))
        if self._answer:
            self.reply(header.source, header.sequence)

    def reply(self, source: int, sequence: int, level: bytes = _STATE_POWER) -> None:
        """Deliver a StatePower the way the background receiver would."""
        header = LifxHeader.create(
            pkt_type=Device.StatePower.PKT_TYPE,
            source=source,
            target=bytes.fromhex(_SERIAL) + b"\x00\x00",
            sequence=sequence,
            payload_size=len(level),
        )
        key = (source, sequence, _SERIAL)
        self._conn._pending_requests[key].put_nowait((header, level))

    def attach(self) -> Any:
        assert self._conn._transport is not None
        return patch.object(self._conn._transport, "send", self.send)


class TestMessageIdentity:
    """One source per connection, a new sequence per message."""

    async def test_requests_share_a_source_and_count_up(self) -> None:
        conn = _connection()
        await conn.open()
        wire = _Wire(conn, answer=True)
        try:
            with wire.attach():
                for _ in range(3):
                    await conn.request(Device.GetPower(), timeout=1.0)
        finally:
            await conn.close()

        assert len({source for source, _ in wire.sent}) == 1
        assert [sequence for _, sequence in wire.sent] == [0, 1, 2]

    async def test_source_survives_reopening(self) -> None:
        conn = _connection()
        wire = _Wire(conn, answer=True)
        for _ in range(2):
            await conn.open()
            try:
                with wire.attach():
                    await conn.request(Device.GetPower(), timeout=1.0)
            finally:
                await conn.close()

        (first, second) = wire.sent
        assert first[0] == second[0]
        assert second[1] == first[1] + 1

    async def test_connections_use_different_sources(self) -> None:
        assert len({_connection()._source for _ in range(5)}) == 5

    async def test_overlapping_requests_get_their_own_replies(self) -> None:
        """Replies arriving in reverse order still reach the right request."""
        conn = _connection()
        await conn.open()
        wire = _Wire(conn, answer=False)
        try:
            with wire.attach():
                tasks = [
                    asyncio.create_task(conn.request(Device.GetPower(), timeout=5.0))
                    for _ in range(4)
                ]
                while len(wire.sent) < 4:
                    await asyncio.sleep(0)
                sent = list(wire.sent)
                for level, (source, sequence) in reversed(list(enumerate(sent))):
                    wire.reply(source, sequence, level.to_bytes(2, "little"))
                replies = await asyncio.gather(*tasks)
        finally:
            await conn.close()

        assert len({source for source, _ in sent}) == 1
        assert [reply.level for reply in replies] == [0, 1, 2, 3]

    async def test_retransmits_never_borrow_another_requests_sequence(self) -> None:
        conn = _connection()
        await conn.open()
        wire = _Wire(conn, answer=False)
        try:
            with (
                wire.attach(),
                patch("lifx.network.connection.REQUEST_RETRANSMIT_GAPS", (0.01,)),
            ):
                results = await asyncio.gather(
                    *(conn.request(Device.GetPower(), timeout=0.1) for _ in range(3)),
                    return_exceptions=True,
                )
        finally:
            await conn.close()

        assert all(isinstance(result, LifxTimeoutError) for result in results)
        assert len(wire.sent) > 3
        assert len(set(wire.sent)) == len(wire.sent)

    async def test_wrapped_sequence_skips_one_still_waiting(self) -> None:
        conn = _connection()
        waiting: asyncio.Queue[Any] = asyncio.Queue()
        conn._pending_requests[(conn._source, 1, _SERIAL)] = waiting

        issued = [conn._allocate_message_id() for _ in range(256)]

        assert {source for source, _ in issued} == {conn._source}
        assert [sequence for _, sequence in issued] == [0, *range(2, 256), 0]

    async def test_new_source_when_every_sequence_is_waiting(self) -> None:
        conn = _connection()
        original = conn._source
        waiting: asyncio.Queue[Any] = asyncio.Queue()
        for sequence in range(256):
            conn._pending_requests[(original, sequence, _SERIAL)] = waiting

        first, second = conn._allocate_message_id(), conn._allocate_message_id()

        assert first[0] == second[0] == conn._source != original
        assert [first[1], second[1]] == [0, 1]


class TestSendPacketIdentity:
    """send_packet() fills in whatever the caller leaves out."""

    @pytest.mark.parametrize("given", [{}, {"source": 77}])
    async def test_missing_identity_comes_from_the_connection(
        self, given: dict[str, int]
    ) -> None:
        conn = _connection()
        await conn.open()
        try:
            assert conn._transport is not None
            with patch.object(conn._transport, "send", AsyncMock()) as send:
                await conn.send_packet(Device.GetPower(), **given)
                await conn.send_packet(Device.GetPower(), **given)
        finally:
            await conn.close()

        headers = [LifxHeader.unpack(call.args[0][:36]) for call in send.call_args_list]
        source = given.get("source", conn._source)
        assert [header.source for header in headers] == [source, source]
        assert [header.sequence for header in headers] == [0, 1]

    async def test_chosen_sequence_cannot_answer_a_waiting_request(self) -> None:
        """A raw send reusing a waiting request's sequence keeps its reply out
        of that request, even when the raw reply arrives first."""
        loop = asyncio.get_running_loop()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as device:
            device.bind(("127.0.0.1", 0))
            device.setblocking(False)
            conn = DeviceConnection(
                serial=_SERIAL, ip="127.0.0.1", port=device.getsockname()[1]
            )

            async def receive(pkt_type: int) -> tuple[LifxHeader, Any]:
                """Next message of a type, passing over any retransmits."""
                while True:
                    data, sender = await loop.sock_recvfrom(device, 2048)
                    header = LifxHeader.unpack(data[:36])
                    if header.pkt_type == pkt_type:
                        return header, sender

            async def answer(
                asked: LifxHeader, sender: Any, pkt_type: int, payload: bytes
            ) -> None:
                header = LifxHeader.create(
                    pkt_type=pkt_type,
                    source=asked.source,
                    target=asked.target,
                    sequence=asked.sequence,
                    payload_size=len(payload),
                )
                await loop.sock_sendto(device, header.pack() + payload, sender)

            await conn.open()
            try:
                async with asyncio.timeout(HANG_GUARD_TIMEOUT):
                    request = asyncio.create_task(conn.request(Device.GetPower()))
                    power, sender = await receive(Device.GetPower.PKT_TYPE)
                    await conn.send_packet(
                        Device.GetLabel(), sequence=power.sequence, res_required=True
                    )
                    label, _ = await receive(Device.GetLabel.PKT_TYPE)
                    await answer(
                        label,
                        sender,
                        Device.StateLabel.PKT_TYPE,
                        b"raw".ljust(32, b"\0"),
                    )
                    await answer(
                        power, sender, Device.StatePower.PKT_TYPE, _STATE_POWER
                    )
                    reply = await request
            finally:
                await conn.close()

        assert label.sequence == power.sequence
        assert label.source != power.source
        assert isinstance(reply, Device.StatePower)


class TestReplyType:
    """A reply only counts if its type can answer the request."""

    async def _ask(
        self,
        packet: Any,
        replies: list[tuple[int, bytes]],
        timeout: float = HANG_GUARD_TIMEOUT,
    ) -> Any:
        """Send ``packet`` and answer its first message with each reply."""
        conn = _connection(max_retries=0)
        await conn.open()

        async def send(message: bytes, _address: Any) -> None:
            asked = LifxHeader.unpack(message[:36])
            queue = conn._pending_requests[(asked.source, asked.sequence, _SERIAL)]
            for pkt_type, payload in replies:
                header = LifxHeader.create(
                    pkt_type=pkt_type,
                    source=asked.source,
                    target=asked.target,
                    sequence=asked.sequence,
                    payload_size=len(payload),
                )
                queue.put_nowait((header, payload))

        try:
            assert conn._transport is not None
            with patch.object(conn._transport, "send", send):
                return await conn.request(packet, timeout=timeout)
        finally:
            await conn.close()

    @pytest.mark.parametrize(
        ("packet", "wrong", "right", "expected"),
        [
            (
                Device.GetPower(),
                (Device.StateLabel.PKT_TYPE, bytes(32)),
                (Device.StatePower.PKT_TYPE, _STATE_POWER),
                Device.StatePower(level=65535),
            ),
            (
                Device.SetPower(level=0),
                (Device.StatePower.PKT_TYPE, _STATE_POWER),
                (_ACKNOWLEDGEMENT, b""),
                True,
            ),
            (
                Device.EchoRequest(payload=b"ping".ljust(64, b"\0")),
                (Device.StatePower.PKT_TYPE, _STATE_POWER),
                (Device.EchoResponse.PKT_TYPE, b"ping".ljust(64, b"\0")),
                Device.EchoResponse(payload=b"ping".ljust(64, b"\0")),
            ),
        ],
        ids=["get", "set", "echo"],
    )
    async def test_wrong_type_is_passed_over(
        self,
        packet: Any,
        wrong: tuple[int, bytes],
        right: tuple[int, bytes],
        expected: Any,
    ) -> None:
        assert await self._ask(packet, [wrong, right]) == expected

    async def test_only_wrong_types_is_no_reply(self) -> None:
        with pytest.raises(LifxTimeoutError):
            await self._ask(
                Device.SetPower(level=0),
                [(Device.StatePower.PKT_TYPE, _STATE_POWER)],
                timeout=0.05,
            )

    async def test_one_zone_request_accepts_state_zone(self) -> None:
        reply = await self._ask(
            MultiZone.GetColorZones(start_index=0, end_index=0),
            [(MultiZone.StateZone.PKT_TYPE, bytes(10))],
        )
        assert isinstance(reply, MultiZone.StateZone)

    @pytest.mark.parametrize(
        "packet",
        [
            Device.GetPower(),
            Device.SetPower(level=0),
            Device.EchoRequest(payload=bytes(64)),
        ],
        ids=["get", "set", "echo"],
    )
    async def test_unhandled_is_still_reported(self, packet: Any) -> None:
        unhandled = packet.PKT_TYPE.to_bytes(2, "little")
        with pytest.raises(LifxUnsupportedCommandError):
            await self._ask(packet, [(Device.StateUnhandled.PKT_TYPE, unhandled)])
