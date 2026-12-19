"""Software effects and serialized lights (ADR 0003).

A light on host firmware 1.x takes one request at a time. An effect that
streams frames would either bypass that queue, over the Animator's own socket,
or hold it up for every other request to the light, so the conductor leaves
such a light out of a frame-streaming effect and logs a WARNING. An effect
that writes each light only now and then, such as the colour loop, goes
through the queue and still runs.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from lifx.devices.light import Light
from lifx.effects import EffectColorloop, EffectFlicker, EffectRainbow
from lifx.effects.conductor import Conductor
from lifx.network import device_gate

SERIAL = "d073d5c00001"


def _light(*, major: int | None) -> Light:
    light = Light(SERIAL, "192.0.2.30")
    if major is not None:
        device_gate.observe_host_firmware(SERIAL, None, major)
    return light


@pytest.fixture
def compatible(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Every effect's own compatibility check says yes, with no network."""
    check = AsyncMock(return_value=True)
    for effect in (EffectColorloop, EffectFlicker, EffectRainbow):
        monkeypatch.setattr(effect, "is_light_compatible", check)
    return check


class TestFrameStreamingEffects:
    @pytest.mark.parametrize("effect_class", [EffectFlicker, EffectRainbow])
    async def test_a_serialized_light_is_left_out_with_a_warning(
        self,
        compatible: AsyncMock,
        caplog: pytest.LogCaptureFixture,
        effect_class: type,
    ) -> None:
        light = _light(major=1)

        with caplog.at_level(logging.WARNING, logger="lifx.effects.conductor"):
            kept = await Conductor()._filter_compatible_lights(effect_class(), [light])

        assert kept == []
        assert "skip_serialized" in caplog.text
        compatible.assert_not_awaited()

    async def test_a_newer_light_takes_part(self, compatible: AsyncMock) -> None:
        light = _light(major=3)

        kept = await Conductor()._filter_compatible_lights(EffectFlicker(), [light])

        assert kept == [light]

    async def test_a_light_of_unknown_firmware_takes_part(
        self, compatible: AsyncMock
    ) -> None:
        light = _light(major=None)

        kept = await Conductor()._filter_compatible_lights(EffectFlicker(), [light])

        assert kept == [light]

    async def test_only_the_serialized_light_is_left_out(
        self, compatible: AsyncMock
    ) -> None:
        old = _light(major=1)
        new = Light("d073d5c00002", "192.0.2.31")
        device_gate.observe_host_firmware("d073d5c00002", None, 3)

        kept = await Conductor()._filter_compatible_lights(EffectRainbow(), [old, new])

        assert kept == [new]

    async def test_start_effect_on_a_serialized_light_changes_nothing(
        self, compatible: AsyncMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        light = _light(major=1)
        light.connection.request = AsyncMock()  # type: ignore[method-assign]

        await light.start_effect(EffectFlicker())

        light.connection.request.assert_not_awaited()


class TestColourLoop:
    async def test_colour_loop_still_runs_on_a_serialized_light(
        self, compatible: AsyncMock
    ) -> None:
        light = _light(major=1)

        kept = await Conductor()._filter_compatible_lights(EffectColorloop(), [light])

        assert kept == [light]
        compatible.assert_awaited_once()

    async def test_colour_loop_prepares_without_tripping_the_animator_guard(
        self,
    ) -> None:
        light = _light(major=1)

        writers = await Conductor()._create_animators(EffectColorloop(), [light])

        assert len(writers) == 1
