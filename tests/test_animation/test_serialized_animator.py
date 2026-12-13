"""Streaming frames to a serialized light needs an opt-in (ADR 0003).

A light on host firmware 1.x reboots when a packet reaches it while it is
still answering the previous one. The library keeps its requests apart with a
shared queue, but the Animator sends frames over its own socket, outside that
queue. So every Animator entry point refuses a light known to be serialized
unless the caller passes ``enable_serialized=True``, the same way
``enable_thread`` works for Thread lights. A light whose firmware is not known
yet is not refused.
"""

from __future__ import annotations

import pytest

from lifx.animation.animator import Animator
from lifx.devices.light import Light
from lifx.exceptions import LifxUnsupportedCommandError
from lifx.network import device_gate
from lifx.protocol.models import Serial
from tests.test_animation.conftest import MockUdpSocket

SERIAL = "d073d5b00001"
FRAME = [(0, 0, 65535, 3500)]


def _light(*, major: int | None) -> Light:
    """A light whose host firmware reply reported ``major``, or none yet."""
    light = Light(SERIAL, "192.0.2.20")
    if major is not None:
        device_gate.observe_host_firmware(SERIAL, None, major)
    return light


class TestPrepare:
    async def test_a_serialized_light_is_refused(self) -> None:
        with pytest.raises(LifxUnsupportedCommandError, match="enable_serialized=True"):
            await _light(major=1).animator.prepare()

    async def test_the_refusal_names_the_entry_point(self) -> None:
        with pytest.raises(
            LifxUnsupportedCommandError, match=r"^Animator\.prepare\(\)"
        ):
            await _light(major=1).animator.prepare()

    async def test_a_serialized_light_streams_with_the_keyword(self) -> None:
        light = _light(major=1)

        assert await light.animator.prepare(enable_serialized=True) is light.animator

    async def test_a_light_of_unknown_firmware_is_not_refused(self) -> None:
        light = _light(major=None)

        assert await light.animator.prepare() is light.animator

    @pytest.mark.parametrize("major", [2, 3])
    async def test_a_newer_light_is_not_refused(self, major: int) -> None:
        light = _light(major=major)

        assert await light.animator.prepare() is light.animator

    async def test_a_hint_counts_as_known(self) -> None:
        light = Light(SERIAL, "192.0.2.20", serialized=True)

        with pytest.raises(LifxUnsupportedCommandError):
            await light.animator.prepare()


class TestSendFrame:
    def test_a_serialized_light_is_refused_without_an_opt_in(
        self, mock_udp_socket: MockUdpSocket
    ) -> None:
        light = _light(major=1)

        with pytest.raises(
            LifxUnsupportedCommandError, match=r"^Animator\.send_frame\(\)"
        ):
            light.animator.send_frame(FRAME)

        mock_udp_socket.sock.sendto.assert_not_called()

    async def test_the_opt_in_lets_frames_through(
        self, mock_udp_socket: MockUdpSocket
    ) -> None:
        light = _light(major=1)
        await light.animator.prepare(enable_serialized=True)

        stats = light.animator.send_frame(FRAME)

        assert stats.packets_sent == 1

    def test_a_light_that_turns_out_serialized_is_refused_from_then_on(
        self, mock_udp_socket: MockUdpSocket
    ) -> None:
        light = _light(major=None)
        assert light.animator.send_frame(FRAME).packets_sent == 1

        device_gate.observe_host_firmware(SERIAL, None, 1)

        with pytest.raises(LifxUnsupportedCommandError):
            light.animator.send_frame(FRAME)


class TestDeprecatedFactories:
    def test_for_light_refuses_without_the_keyword(self) -> None:
        light = _light(major=1)

        with pytest.warns(DeprecationWarning):
            with pytest.raises(
                LifxUnsupportedCommandError, match=r"^Animator\.for_light\(\)"
            ):
                Animator.for_light(light)

    def test_for_light_takes_the_keyword(self, mock_udp_socket: MockUdpSocket) -> None:
        light = _light(major=1)

        with pytest.warns(DeprecationWarning):
            animator = Animator.for_light(light, enable_serialized=True)

        assert animator is light.animator
        assert animator.send_frame(FRAME).packets_sent == 1


class TestDirectlyConstructed:
    async def test_an_animator_without_a_device_is_checked_by_serial(self) -> None:
        light = _light(major=1)
        geometry = light._animation_geometry()
        assert geometry is not None
        framebuffer, generator = geometry
        animator = Animator(
            light.ip, Serial.from_string(SERIAL), framebuffer, generator
        )
        try:
            with pytest.raises(LifxUnsupportedCommandError):
                await animator.prepare()
            assert await animator.prepare(enable_serialized=True) is animator
            assert await animator._prepare_geometry() is animator
        finally:
            animator.close()
