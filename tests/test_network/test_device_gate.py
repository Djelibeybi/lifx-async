"""The per-device request gate for serialized devices (ADR 0003).

A device on host firmware major version 1, or whose firmware is not known yet,
gets one request at a time, in arrival order, with SERIALIZED_REQUEST_GAP after
each completes. Any other device passes at once. These tests drive the gate
directly; the emulator tests in test_serialized_devices.py check the wire.
"""

from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import AsyncMock, patch

import pytest

from lifx.exceptions import LifxTimeoutError
from lifx.network import device_gate
from lifx.network.connection import DeviceConnection
from lifx.protocol.packets import Device

SERIAL = "d073d5a00001"
OTHER_SERIAL = "d073d5a00002"
ADDRESS = ("192.0.2.50", 56700, 0)


@pytest.fixture
def short_gap(monkeypatch: pytest.MonkeyPatch) -> float:
    gap = 0.05
    monkeypatch.setattr(device_gate, "SERIALIZED_REQUEST_GAP", gap)
    return gap


@pytest.fixture
def no_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(device_gate, "SERIALIZED_REQUEST_GAP", 0.0)


def _deadline(seconds: float = 5.0) -> float:
    return time.monotonic() + seconds


class _Recorder:
    """Requests that hold the gate for a while and record when they ran."""

    def __init__(self) -> None:
        self.spans: list[tuple[str, float, float]] = []
        self.active = 0
        self.most_active = 0

    async def request(
        self,
        name: str,
        gate: device_gate.DeviceGate,
        hold: float = 0.02,
        timeout: float = 5.0,
    ) -> None:
        lease = await gate.acquire(_deadline(timeout))
        start = time.monotonic()
        self.active += 1
        self.most_active = max(self.most_active, self.active)
        try:
            await asyncio.sleep(hold)
        finally:
            self.active -= 1
            self.spans.append((name, start, time.monotonic()))
            if lease is not None:
                lease.release()

    @property
    def order(self) -> list[str]:
        return [name for name, _start, _end in sorted(self.spans, key=lambda s: s[1])]


async def _spawn_in_order(*coros: object) -> list[asyncio.Task[None]]:
    """Start tasks one loop turn apart, so they reach the gate in this order."""
    tasks = []
    for coro in coros:
        tasks.append(asyncio.ensure_future(coro))  # type: ignore[arg-type]
        await asyncio.sleep(0)
    return tasks


class TestSerializedGate:
    async def test_waiters_run_in_arrival_order_and_never_together(
        self, no_gap: None
    ) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        device_gate.observe_host_firmware(SERIAL, None, 1)
        recorder = _Recorder()

        tasks = await _spawn_in_order(
            *(recorder.request(f"r{i}", gate) for i in range(6))
        )
        await asyncio.gather(*tasks)

        assert recorder.order == [f"r{i}" for i in range(6)]
        assert recorder.most_active == 1

    async def test_unknown_firmware_is_gated_too(self, no_gap: None) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        assert gate.serialized is None
        recorder = _Recorder()

        await asyncio.gather(*(recorder.request(f"r{i}", gate) for i in range(4)))

        assert recorder.most_active == 1

    async def test_the_next_request_waits_the_gap_after_completion(
        self, short_gap: float
    ) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        device_gate.observe_host_firmware(SERIAL, None, 1)
        recorder = _Recorder()

        tasks = await _spawn_in_order(
            *(recorder.request(f"r{i}", gate, hold=0.01) for i in range(3))
        )
        await asyncio.gather(*tasks)

        spans = sorted(recorder.spans, key=lambda s: s[1])
        for (_, _, previous_end), (_, next_start, _) in zip(
            spans, spans[1:], strict=False
        ):
            # A little slack for the clock reads either side of the release
            assert next_start - previous_end >= short_gap * 0.9

    async def test_a_request_that_never_went_out_does_not_restart_the_gap(
        self, short_gap: float
    ) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        lease = await gate.acquire(_deadline())
        assert lease is not None
        lease.release(sent=False)

        start = time.monotonic()
        second = await gate.acquire(_deadline())
        assert second is not None
        second.release()

        assert time.monotonic() - start < short_gap

    async def test_release_is_idempotent(self, no_gap: None) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        lease = await gate.acquire(_deadline())
        assert lease is not None
        lease.release()
        lease.release()

        again = await gate.acquire(_deadline(0.5))
        assert again is not None
        again.release()


class TestTimeoutsAndCancellation:
    async def test_a_waiter_whose_deadline_passes_times_out_unsent(
        self, no_gap: None
    ) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        recorder = _Recorder()

        holder = asyncio.ensure_future(recorder.request("holder", gate, hold=0.3))
        await asyncio.sleep(0)
        doomed = asyncio.ensure_future(
            recorder.request("doomed", gate, hold=0.0, timeout=0.1)
        )
        await asyncio.sleep(0)
        behind = asyncio.ensure_future(recorder.request("behind", gate, hold=0.0))

        with pytest.raises(TimeoutError):
            await doomed
        await asyncio.gather(holder, behind)

        assert recorder.order == ["holder", "behind"]

    async def test_a_deadline_that_ends_inside_the_gap_times_out(
        self, short_gap: float
    ) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        lease = await gate.acquire(_deadline())
        assert lease is not None
        lease.release()

        with pytest.raises(TimeoutError):
            await gate.acquire(_deadline(short_gap / 2))

        # The gate is free again for a request with time to wait the gap.
        after = await gate.acquire(_deadline())
        assert after is not None
        after.release()

    async def test_a_gap_that_overruns_the_deadline_times_out_unsent(
        self, short_gap: float
    ) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        lease = await gate.acquire(_deadline())
        assert lease is not None
        lease.release()

        # The gap fits the deadline, but a busy loop resumes the request
        # only after the deadline has passed.
        loop = asyncio.get_running_loop()
        loop.call_later(short_gap / 4, time.sleep, short_gap * 2)
        with pytest.raises(TimeoutError):
            await gate.acquire(_deadline(short_gap * 1.5))

        assert gate._holders == 0
        after = await gate.acquire(_deadline())
        assert after is not None
        after.release()

    async def test_a_past_deadline_fails_at_once(self, no_gap: None) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        lease = await gate.acquire(_deadline())
        assert lease is not None
        try:
            with pytest.raises(TimeoutError):
                await gate.acquire(time.monotonic() - 1)
        finally:
            lease.release()

    async def test_a_cancelled_waiter_leaves_the_queue(self, no_gap: None) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        recorder = _Recorder()

        holder = asyncio.ensure_future(recorder.request("holder", gate, hold=0.1))
        await asyncio.sleep(0)
        cancelled = asyncio.ensure_future(recorder.request("cancelled", gate))
        await asyncio.sleep(0)
        behind = asyncio.ensure_future(recorder.request("behind", gate))
        await asyncio.sleep(0)

        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        await asyncio.wait_for(asyncio.gather(holder, behind), timeout=2.0)

        assert recorder.order == ["holder", "behind"]
        assert not gate._waiters

    async def test_a_waiter_cancelled_in_the_gap_hands_the_gate_on(
        self, short_gap: float
    ) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        first = await gate.acquire(_deadline())
        assert first is not None
        first.release()

        waiting_out_the_gap = asyncio.ensure_future(gate.acquire(_deadline()))
        await asyncio.sleep(short_gap / 4)
        waiting_out_the_gap.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting_out_the_gap

        after = await asyncio.wait_for(gate.acquire(_deadline()), timeout=1.0)
        assert after is not None
        after.release()


class TestParallelVerdict:
    async def test_a_parallel_device_is_not_gated(self) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        device_gate.observe_host_firmware(SERIAL, None, 3)
        recorder = _Recorder()

        await asyncio.gather(*(recorder.request(f"r{i}", gate) for i in range(5)))

        assert recorder.most_active == 5

    @pytest.mark.parametrize("major", [0, 2, 3, 4])
    async def test_only_major_version_one_is_serialized(self, major: int) -> None:
        device_gate.observe_host_firmware(SERIAL, None, major)
        assert device_gate.serialized(SERIAL) is False

        device_gate.observe_host_firmware(OTHER_SERIAL, None, 1)
        assert device_gate.serialized(OTHER_SERIAL) is True

    async def test_a_parallel_verdict_releases_every_waiter(self, no_gap: None) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        recorder = _Recorder()

        probe = asyncio.ensure_future(recorder.request("probe", gate, hold=0.1))
        await asyncio.sleep(0)
        waiters = [
            asyncio.ensure_future(recorder.request(f"w{i}", gate, hold=0.1))
            for i in range(4)
        ]
        await asyncio.sleep(0.02)
        assert recorder.active == 1

        # The probe's reply reveals a modern device while it still holds the gate.
        device_gate.observe_host_firmware(SERIAL, None, 3)
        await asyncio.wait_for(asyncio.gather(probe, *waiters), timeout=2.0)

        assert recorder.most_active == 5


class TestHints:
    async def test_a_hint_fills_an_unknown_verdict(self) -> None:
        device_gate.set_hint(SERIAL, False)
        assert device_gate.serialized(SERIAL) is False

        device_gate.set_hint(SERIAL, None)
        assert device_gate.serialized(SERIAL) is None

    async def test_an_observation_outranks_a_hint_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        device_gate.set_hint(SERIAL, False)

        with caplog.at_level("WARNING", logger="lifx.network.device_gate"):
            device_gate.observe_host_firmware(SERIAL, None, 1)

        assert device_gate.serialized(SERIAL) is True
        assert "hint_overridden" in caplog.text

    async def test_a_hint_never_replaces_an_observation(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        device_gate.observe_host_firmware(SERIAL, None, 1)

        with caplog.at_level("WARNING", logger="lifx.network.device_gate"):
            device_gate.set_hint(SERIAL, False)

        assert device_gate.serialized(SERIAL) is True
        assert "hint_ignored" in caplog.text

    async def test_an_agreeing_hint_is_silent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING", logger="lifx.network.device_gate"):
            device_gate.set_hint(SERIAL, True)
            device_gate.observe_host_firmware(SERIAL, None, 1)

        assert not caplog.records

    async def test_the_placeholder_serial_has_no_verdict(self) -> None:
        assert device_gate.serialized("000000000000") is None


class TestKeys:
    async def test_every_connection_to_a_serial_shares_one_gate(self) -> None:
        assert device_gate.gate_for(SERIAL, ADDRESS) is device_gate.gate_for(
            SERIAL, None
        )

    async def test_an_address_points_to_its_serial(self) -> None:
        serial_gate = device_gate.gate_for(SERIAL, ADDRESS)

        assert device_gate.gate_for("000000000000", ADDRESS) is serial_gate

    async def test_an_address_gate_moves_to_the_serial_once_learned(
        self, short_gap: float
    ) -> None:
        address_gate = device_gate.gate_for(None, ADDRESS)
        device_gate.observe_host_firmware(None, ADDRESS, 1)
        recorder = _Recorder()

        holder = asyncio.ensure_future(
            recorder.request("holder", address_gate, hold=0.1)
        )
        await asyncio.sleep(0)
        waiting = asyncio.ensure_future(recorder.request("waiting", address_gate))
        await asyncio.sleep(0)

        device_gate.learn_serial(ADDRESS, SERIAL)
        serial_gate = device_gate.gate_for(None, ADDRESS)

        assert serial_gate is device_gate.gate_for(SERIAL, None)
        assert serial_gate is not address_gate
        # What the stand-in learned carries over.
        assert serial_gate.serialized is True

        # A request made through the serial joins the same queue as the ones
        # already holding or waiting on the stand-in.
        after = asyncio.ensure_future(recorder.request("after", serial_gate))
        await asyncio.wait_for(asyncio.gather(holder, waiting, after), timeout=2.0)

        assert recorder.order == ["holder", "waiting", "after"]
        assert recorder.most_active == 1
        spans = sorted(recorder.spans, key=lambda span: span[1])
        for (_, _, previous_end), (_, next_start, _) in zip(
            spans, spans[1:], strict=False
        ):
            assert next_start - previous_end >= short_gap * 0.9

    async def test_a_merge_waits_for_requests_in_flight_on_both_gates(
        self, no_gap: None
    ) -> None:
        serial_gate = device_gate.gate_for(SERIAL, None)
        address_gate = device_gate.gate_for(None, ADDRESS)
        device_gate.observe_host_firmware(SERIAL, None, 1)
        device_gate.observe_host_firmware(None, ADDRESS, 1)
        # One connection by serial and one by address each have a request
        # in flight before anything ties the address to the serial.
        on_serial = await serial_gate.acquire(_deadline())
        on_address = await address_gate.acquire(_deadline())
        assert on_serial is not None
        assert on_address is not None
        queued = asyncio.ensure_future(address_gate.acquire(_deadline()))
        await asyncio.sleep(0)

        device_gate.learn_serial(ADDRESS, SERIAL)
        fresh = asyncio.ensure_future(serial_gate.acquire(_deadline()))
        await asyncio.sleep(0.02)
        assert not queued.done()
        assert not fresh.done()

        on_serial.release()
        await asyncio.sleep(0.02)
        # One request is still in flight on the merged gate.
        assert not queued.done()
        assert not fresh.done()

        on_address.release()
        first = await asyncio.wait_for(queued, timeout=1.0)
        assert first is not None
        await asyncio.sleep(0.02)
        assert not fresh.done()
        first.release()
        second = await asyncio.wait_for(fresh, timeout=1.0)
        assert second is not None
        second.release()
        assert serial_gate._holders == 0

    async def test_a_request_in_its_gap_waits_for_one_in_flight_after_a_merge(
        self, short_gap: float
    ) -> None:
        address_gate = device_gate.gate_for(None, ADDRESS)
        serial_gate = device_gate.gate_for(SERIAL, None)
        device_gate.observe_host_firmware(None, ADDRESS, 1)
        device_gate.observe_host_firmware(SERIAL, None, 1)
        first = await address_gate.acquire(_deadline())
        assert first is not None
        first.release()
        # Owns the address gate, sleeping out the gap after ``first``.
        sleeper = asyncio.ensure_future(address_gate.acquire(_deadline()))
        await asyncio.sleep(0)
        on_serial = await serial_gate.acquire(_deadline())
        assert on_serial is not None

        device_gate.learn_serial(ADDRESS, SERIAL)
        # Well past the end of the address gate's gap.
        await asyncio.sleep(short_gap * 3)
        assert not sleeper.done()

        on_serial.release()
        released_at = time.monotonic()
        lease = await asyncio.wait_for(sleeper, timeout=1.0)
        assert lease is not None
        assert time.monotonic() - released_at >= short_gap * 0.9
        lease.release()
        assert serial_gate._holders == 0

    async def test_two_requests_in_their_gaps_go_one_at_a_time_after_a_merge(
        self, short_gap: float
    ) -> None:
        address_gate = device_gate.gate_for(None, ADDRESS)
        serial_gate = device_gate.gate_for(SERIAL, None)
        device_gate.observe_host_firmware(None, ADDRESS, 1)
        device_gate.observe_host_firmware(SERIAL, None, 1)
        for gate in (address_gate, serial_gate):
            lease = await gate.acquire(_deadline())
            assert lease is not None
            lease.release()
        recorder = _Recorder()
        tasks = await _spawn_in_order(
            recorder.request("by_address", address_gate, hold=0.05),
            recorder.request("by_serial", serial_gate, hold=0.05),
        )

        device_gate.learn_serial(ADDRESS, SERIAL)
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)

        assert recorder.most_active == 1
        assert sorted(recorder.order) == ["by_address", "by_serial"]
        assert serial_gate._holders == 0

    async def test_a_waiter_that_gives_up_after_a_merge_leaves_the_queue(
        self, no_gap: None
    ) -> None:
        address_gate = device_gate.gate_for(None, ADDRESS)
        holder = await address_gate.acquire(_deadline())
        assert holder is not None
        doomed = asyncio.ensure_future(address_gate.acquire(_deadline()))
        await asyncio.sleep(0)

        device_gate.learn_serial(ADDRESS, SERIAL)
        doomed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await doomed

        serial_gate = device_gate.gate_for(SERIAL, None)
        assert not serial_gate._waiters
        holder.release()
        assert serial_gate._holders == 0

    async def test_a_known_serial_keeps_its_own_verdict_on_merge(self) -> None:
        device_gate.observe_host_firmware(SERIAL, None, 3)
        device_gate.set_hint(SERIAL, False)
        device_gate.gate_for(None, ADDRESS)._set_hint(True)
        device_gate.observe_host_firmware(None, ADDRESS, 1)

        device_gate.learn_serial(ADDRESS, SERIAL)

        gate = device_gate.gate_for(SERIAL, None)
        assert gate.serialized is False
        assert gate._hint is False

    async def test_an_unknown_serial_takes_the_address_hint_on_merge(self) -> None:
        device_gate.gate_for(None, ADDRESS)._set_hint(True)

        device_gate.learn_serial(ADDRESS, SERIAL)

        assert device_gate.serialized(SERIAL) is True

    async def test_learning_the_placeholder_changes_nothing(self) -> None:
        gate = device_gate.gate_for(None, ADDRESS)
        device_gate.learn_serial(ADDRESS, "000000000000")

        assert device_gate.gate_for(None, ADDRESS) is gate


class TestEventLoops:
    def test_the_same_device_from_two_loops_in_turn(self) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        device_gate.observe_host_firmware(SERIAL, None, 1)

        async def use() -> None:
            recorder = _Recorder()
            await asyncio.gather(
                *(recorder.request(f"r{i}", gate, hold=0.005) for i in range(3))
            )
            assert recorder.most_active == 1

        asyncio.run(use())
        asyncio.run(use())

    def test_a_release_wakes_a_waiter_on_another_loop(self) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        device_gate.observe_host_firmware(SERIAL, None, 1)
        held = threading.Event()
        acquired_elsewhere = threading.Event()

        async def other_loop() -> None:
            held.wait(timeout=2.0)
            lease = await gate.acquire(_deadline())
            acquired_elsewhere.set()
            assert lease is not None
            lease.release()

        thread = threading.Thread(target=lambda: asyncio.run(other_loop()))

        async def this_loop() -> None:
            lease = await gate.acquire(_deadline())
            assert lease is not None
            thread.start()
            held.set()
            await asyncio.sleep(0.1)
            assert not acquired_elsewhere.is_set()
            lease.release()

        asyncio.run(this_loop())
        thread.join(timeout=5.0)

        assert acquired_elsewhere.is_set()


class TestConnectionUsesTheGate:
    async def test_queue_time_counts_against_the_timeout(self) -> None:
        conn = DeviceConnection(SERIAL, "192.0.2.60")
        gate = device_gate.gate_for(SERIAL, None)
        holder = await gate.acquire(_deadline())
        assert holder is not None
        try:
            await conn.open()
            with (
                patch.object(conn, "send_packet", AsyncMock()) as send,
                pytest.raises(LifxTimeoutError, match="serialized device"),
            ):
                await conn.request(Device.GetLabel(), timeout=0.2)
            send.assert_not_awaited()
            assert not conn._pending_requests
        finally:
            holder.release()
            await conn.close()

    async def test_a_finished_request_releases_the_gate(self) -> None:
        conn = DeviceConnection(SERIAL, "192.0.2.60", max_retries=0)
        try:
            await conn.open()
            with (
                patch.object(conn, "send_packet", AsyncMock()),
                pytest.raises(LifxTimeoutError),
            ):
                await conn.request(Device.GetLabel(), timeout=0.05)
        finally:
            await conn.close()

        gate = device_gate.gate_for(SERIAL, None)
        assert gate._holders == 0
        lease = await gate.acquire(_deadline(1.0))
        assert lease is not None
        lease.release()


class TestEdges:
    def test_a_gate_needs_a_serial_or_an_address(self) -> None:
        with pytest.raises(ValueError, match="serial or an address"):
            device_gate.gate_for(None, None)

    async def test_a_waiter_on_a_closed_loop_is_skipped(self, no_gap: None) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        holder = await gate.acquire(_deadline())
        assert holder is not None

        closed = asyncio.new_event_loop()
        stranded = device_gate._Waiter(closed.create_future())
        closed.close()
        gate._waiters.append(stranded)
        behind = asyncio.ensure_future(gate.acquire(_deadline()))
        await asyncio.sleep(0)

        holder.release()
        lease = await asyncio.wait_for(behind, timeout=1.0)

        assert stranded.state == device_gate._GONE
        assert lease is not None
        lease.release()

    async def test_a_waiter_handed_the_gate_as_it_is_cancelled_passes_it_on(
        self, no_gap: None
    ) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        holder = await gate.acquire(_deadline())
        assert holder is not None
        handed = asyncio.ensure_future(gate.acquire(_deadline()))
        await asyncio.sleep(0)

        # The release hands the gate over, and the cancel lands before the
        # waiter runs again.
        holder.release()
        handed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await handed

        after = await asyncio.wait_for(gate.acquire(_deadline()), timeout=1.0)
        assert after is not None
        after.release()

    async def test_a_waiter_released_as_it_is_cancelled_still_raises(self) -> None:
        gate = device_gate.gate_for(SERIAL, None)
        holder = await gate.acquire(_deadline())
        assert holder is not None
        waiting = asyncio.ensure_future(gate.acquire(_deadline()))
        await asyncio.sleep(0)

        device_gate.observe_host_firmware(SERIAL, None, 3)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        holder.release()

    async def test_a_malformed_firmware_reply_teaches_nothing(self) -> None:
        conn = DeviceConnection(SERIAL, "192.0.2.60")
        header = AsyncMock(target_serial=bytes.fromhex(SERIAL))

        conn._observe_host_firmware(header, b"")

        assert device_gate.serialized(SERIAL) is None

    def test_a_connection_not_yet_open_keys_on_its_configured_address(self) -> None:
        conn = DeviceConnection(SERIAL, "192.0.2.61", 56701)

        assert conn._gate_address() == ("192.0.2.61", 56701, 0)
