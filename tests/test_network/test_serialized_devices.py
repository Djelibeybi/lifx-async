"""Serialized devices on the wire, against the embedded emulator (ADR 0003).

A light on host firmware 1.x reboots when a request reaches it while it is
still answering the previous one. These tests give an emulated light a
firmware version and a short reply delay, record every packet it receives and
sends, and check what reached it: on 1.x, never a request while another was
unanswered, and never sooner than the gap after the last answer; on 2.x and
later, setup overlaps as it always has once the firmware is known.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from lifx.devices.light import Light
from lifx.network import device_gate
from lifx.network.connection import DeviceConnection
from lifx.protocol.packets import Device

SERIAL = "d073d5000002"

#: Response packet types a light's setup asks for, each answered late so a
#: request that does not wait for the previous answer lands while it is open.
_SETUP_REPLIES = {
    15: 0.03,  # StateHostFirmware
    19: 0.03,  # StateWifiFirmware
    22: 0.03,  # StatePower
    25: 0.03,  # StateLabel
    33: 0.03,  # StateVersion
    50: 0.03,  # StateLocation
    53: 0.03,  # StateGroup
    107: 0.03,  # LightState
}

_GET_HOST_FIRMWARE = Device.GetHostFirmware.PKT_TYPE


@dataclass(frozen=True)
class _Packet:
    direction: str
    at: float
    pkt_type: int


class _WireLog:
    """An emulator activity observer that keeps one light's packets."""

    def __init__(self, inner: Any, serial: str) -> None:
        self._inner = inner
        self._serial = serial
        self._lock = threading.Lock()
        self.packets: list[_Packet] = []

    def on_packet_received(self, event: Any) -> None:
        if event.target == self._serial:
            with self._lock:
                self.packets.append(_Packet("rx", time.monotonic(), event.packet_type))
        self._inner.on_packet_received(event)

    def on_packet_sent(self, event: Any) -> None:
        if event.device == self._serial:
            with self._lock:
                self.packets.append(_Packet("tx", time.monotonic(), event.packet_type))
        self._inner.on_packet_sent(event)

    def snapshot(self) -> list[_Packet]:
        with self._lock:
            return sorted(self.packets, key=lambda packet: packet.at)

    def requests(self) -> list[_Packet]:
        return [packet for packet in self.snapshot() if packet.direction == "rx"]

    def overlaps(self) -> int:
        """How many requests arrived while an earlier one was unanswered."""
        open_requests = 0
        overlaps = 0
        for packet in self.snapshot():
            if packet.direction == "rx":
                if open_requests:
                    overlaps += 1
                open_requests += 1
            else:
                open_requests = max(0, open_requests - 1)
        return overlaps

    def shortest_pause(self) -> float:
        """The shortest time between an answer and the next request."""
        shortest = float("inf")
        last_answer: float | None = None
        for packet in self.snapshot():
            if packet.direction == "tx":
                last_answer = packet.at
            elif last_answer is not None:
                shortest = min(shortest, packet.at - last_answer)
        return shortest


@pytest.fixture
async def emulated_light(
    emulator_server: tuple[int, Any, Any],
    emulator_server_with_scenarios: Any,
) -> Any:
    """Configure the emulated light and record what reaches it."""
    _port, server, _sm = emulator_server

    @contextmanager
    def record() -> Iterator[_WireLog]:
        inner = server.activity_observer
        log = _WireLog(inner, SERIAL)
        server.activity_observer = log
        try:
            yield log
        finally:
            server.activity_observer = inner

    async def start(major: int, minor: int) -> tuple[int, Any]:
        server_info, _ = await emulator_server_with_scenarios(
            device_type="color",
            serial=SERIAL,
            scenarios={
                "firmware_version": (major, minor),
                "response_delays": _SETUP_REPLIES,
            },
        )
        return server_info.port, record

    return start


def _light(port: int, **kwargs: Any) -> Light:
    return Light(SERIAL, "127.0.0.1", port=port, timeout=4.0, **kwargs)


@pytest.mark.emulator
class TestFirmwareOne:
    async def test_setup_probes_alone_then_sends_one_request_at_a_time(
        self, emulated_light: Any
    ) -> None:
        port, wire = await emulated_light(1, 22)

        with wire() as log:
            async with _light(port) as light:
                assert light.serialized is True

        requests = log.requests()
        assert requests[0].pkt_type == _GET_HOST_FIRMWARE
        assert len(requests) >= 6
        # GetHostFirmware went once: the probe's answer fed the setup batch.
        assert [r.pkt_type for r in requests].count(_GET_HOST_FIRMWARE) == 1
        assert log.overlaps() == 0
        assert log.shortest_pause() >= device_gate.SERIALIZED_REQUEST_GAP * 0.75

    async def test_two_connections_to_one_light_share_the_queue(
        self, emulated_light: Any
    ) -> None:
        port, wire = await emulated_light(1, 22)
        second = DeviceConnection(SERIAL, "127.0.0.1", port, timeout=4.0)

        async def poll_label() -> None:
            for _ in range(4):
                await second.request(Device.GetLabel())

        try:
            with wire() as log:
                light = _light(port)
                try:
                    await asyncio.gather(light._initialize_state(), poll_label())
                finally:
                    await light.close()
        finally:
            await second.close()

        assert log.overlaps() == 0
        assert log.shortest_pause() >= device_gate.SERIALIZED_REQUEST_GAP * 0.75

    async def test_several_calls_at_once_are_kept_apart(
        self, emulated_light: Any
    ) -> None:
        port, wire = await emulated_light(1, 22)

        with wire() as log:
            async with _light(port) as light:
                await asyncio.gather(
                    light.get_label(),
                    light.get_power(),
                    light.get_color(),
                    light.get_location(),
                    light.get_wifi_firmware(),
                )

        assert log.overlaps() == 0

    async def test_a_false_hint_is_corrected_by_the_reply(
        self, emulated_light: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        port, wire = await emulated_light(1, 22)

        with (
            wire(),
            caplog.at_level(logging.WARNING, logger="lifx.network.device_gate"),
        ):
            light = _light(port, serialized=False)
            try:
                await light.get_host_firmware()
            finally:
                await light.close()

        assert light.serialized is True
        assert "hint_overridden" in caplog.text


@pytest.mark.emulator
class TestNewerFirmware:
    @pytest.mark.parametrize(("major", "minor"), [(3, 90), (2, 80)])
    async def test_setup_runs_in_parallel_after_the_probe(
        self, emulated_light: Any, major: int, minor: int
    ) -> None:
        port, wire = await emulated_light(major, minor)

        with wire() as log:
            async with _light(port) as light:
                assert light.serialized is False

        requests = log.requests()
        assert requests[0].pkt_type == _GET_HOST_FIRMWARE
        # Nothing else went out until the probe was answered...
        first_answer = next(p for p in log.snapshot() if p.direction == "tx")
        assert requests[1].at >= first_answer.at
        # ...and then the setup burst overlapped, as it does without the gate.
        assert log.overlaps() >= 1

    async def test_a_known_device_skips_the_probe(self, emulated_light: Any) -> None:
        port, wire = await emulated_light(3, 90)

        with wire() as log:
            async with _light(port, serialized=False):
                pass

        # The burst went at once: something overlapped the first request.
        assert log.overlaps() >= 1
        first_answer = next(p for p in log.snapshot() if p.direction == "tx")
        assert log.requests()[1].at < first_answer.at
