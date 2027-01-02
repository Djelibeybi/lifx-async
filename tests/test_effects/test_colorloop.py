"""Tests for EffectColorloop."""

import asyncio
import math
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from lifx.animation.animator import AnimatorStats, AnimatorWriter
from lifx.color import HSBK
from lifx.const import KELVIN_NEUTRAL
from lifx.devices.base import Connectivity
from lifx.devices.component.participant import ComponentName
from lifx.effects.base import LIFXEffect
from lifx.effects.colorloop import EffectColorloop
from lifx.effects.frame_effect import (
    FrameContext,
    FrameEffect,
    drop_participant,
    last_frame,
    lend_levels,
    note_setup_levels,
    replace_writer,
)
from lifx.effects.level import Level, ShownLevel, scale_frame
from lifx.exceptions import LifxTimeoutError
from lifx.protocol.protocol_types import LightHsbk
from tests.conftest import HANG_GUARD_TIMEOUT


def test_colorloop_default_parameters() -> None:
    """Test EffectColorloop with default parameters."""
    effect = EffectColorloop()

    assert effect.name == "colorloop"
    assert effect.period == 60
    assert effect.change == 20
    assert effect.spread == 30
    assert effect.brightness is None
    assert effect.saturation_min == 0.8
    assert effect.saturation_max == 1.0
    assert effect.transition is None
    assert effect.synchronized is False
    assert effect.power_on is True


def test_colorloop_custom_parameters() -> None:
    """Test EffectColorloop with custom parameters."""
    effect = EffectColorloop(
        period=30, change=15, spread=45, brightness=0.7, saturation_min=0.9
    )

    assert effect.period == 30
    assert effect.change == 15
    assert effect.spread == 45
    assert effect.brightness == 0.7
    assert effect.saturation_min == 0.9


def test_colorloop_with_transition() -> None:
    """Test EffectColorloop with custom transition time."""
    effect = EffectColorloop(transition=2.5)

    assert effect.transition == 2.5


def test_colorloop_invalid_period() -> None:
    """Test EffectColorloop with invalid period raises ValueError."""
    with pytest.raises(ValueError, match="Period must be positive"):
        EffectColorloop(period=0)


def test_colorloop_invalid_change() -> None:
    """Test EffectColorloop rejects a change that is 0, or 180 or more."""
    for change in (0, 180, 400):
        with pytest.raises(ValueError, match="more than 0 and less than 180"):
            EffectColorloop(change=change)


def test_colorloop_invalid_spread() -> None:
    """Test EffectColorloop with invalid spread raises ValueError."""
    with pytest.raises(ValueError, match="Spread must be 0-360"):
        EffectColorloop(spread=400)


def test_colorloop_invalid_brightness() -> None:
    """Test EffectColorloop with invalid brightness raises ValueError."""
    with pytest.raises(ValueError, match="Brightness must be 0.0-1.0"):
        EffectColorloop(brightness=1.5)


def test_colorloop_invalid_saturation_min() -> None:
    """Test EffectColorloop with invalid saturation_min raises ValueError."""
    with pytest.raises(ValueError, match="Saturation_min must be 0.0-1.0"):
        EffectColorloop(saturation_min=1.5)


def test_colorloop_invalid_saturation_max() -> None:
    """Test EffectColorloop with invalid saturation_max raises ValueError."""
    with pytest.raises(ValueError, match="Saturation_max must be 0.0-1.0"):
        EffectColorloop(saturation_max=1.5)


def test_colorloop_saturation_min_greater_than_max() -> None:
    """Test EffectColorloop with saturation_min > saturation_max raises ValueError."""
    with pytest.raises(ValueError, match="Saturation_min .* must be <="):
        EffectColorloop(saturation_min=0.9, saturation_max=0.5)


def test_colorloop_invalid_transition() -> None:
    """Test EffectColorloop with invalid transition raises ValueError."""
    with pytest.raises(ValueError, match="Transition must be non-negative"):
        EffectColorloop(transition=-1.0)


def test_colorloop_synchronized_mode() -> None:
    """Test EffectColorloop with synchronized=True."""
    effect = EffectColorloop(synchronized=True)

    assert effect.synchronized is True
    assert effect.period == 60
    assert effect.change == 20


def test_colorloop_synchronized_with_custom_params() -> None:
    """Test EffectColorloop with synchronized mode and custom parameters."""
    effect = EffectColorloop(
        period=30, change=15, brightness=0.8, synchronized=True, transition=2.0
    )

    assert effect.synchronized is True
    assert effect.period == 30
    assert effect.change == 15
    assert effect.brightness == 0.8
    assert effect.transition == 2.0


def test_colorloop_inherit_prestate() -> None:
    """Test EffectColorloop inherit_prestate method."""
    effect1 = EffectColorloop()
    effect2 = EffectColorloop()
    other_effect = object()

    # Should inherit from another EffectColorloop
    assert effect1.inherit_prestate(effect2) is True

    # Should not inherit from other effect types
    assert effect1.inherit_prestate(other_effect) is False  # type: ignore


def test_colorloop_repr() -> None:
    """Test EffectColorloop string representation."""
    effect = EffectColorloop(period=30, change=15, spread=45, brightness=0.7)
    repr_str = repr(effect)

    assert "EffectColorloop" in repr_str
    assert "period=30" in repr_str
    assert "change=15" in repr_str
    assert "spread=45" in repr_str
    assert "brightness=0.7" in repr_str
    assert "synchronized=False" in repr_str


def test_colorloop_repr_synchronized() -> None:
    """Test EffectColorloop string representation with synchronized mode."""
    effect = EffectColorloop(synchronized=True)
    repr_str = repr(effect)

    assert "EffectColorloop" in repr_str
    assert "synchronized=True" in repr_str


class TestColorloopInheritance:
    """Tests for EffectColorloop class hierarchy."""

    def test_is_frame_effect(self) -> None:
        """Test EffectColorloop extends FrameEffect."""
        effect = EffectColorloop()
        assert isinstance(effect, FrameEffect)

    def test_is_lifx_effect(self) -> None:
        """Test EffectColorloop still extends LIFXEffect."""
        effect = EffectColorloop()
        assert isinstance(effect, LIFXEffect)

    def test_has_fps(self) -> None:
        """Test EffectColorloop has fps property from FrameEffect."""
        effect = EffectColorloop(period=60, change=20)
        assert effect.fps >= 1.0

    def test_has_duration_none(self) -> None:
        """Test EffectColorloop has duration=None (infinite)."""
        effect = EffectColorloop()
        assert effect.duration is None


class TestColorloopFpsCalculation:
    """Tests for FPS calculation from period/change."""

    def test_default_fps_clamped(self) -> None:
        """Test default params produce FPS >= 20.0 (minimum for smooth multizone)."""
        # period=60, change=20 -> (360/20)/60 = 0.3 -> clamped to 20.0
        effect = EffectColorloop(period=60, change=20)
        assert effect.fps == 20.0

    def test_fast_fps(self) -> None:
        """Test fast params produce higher FPS when exceeding minimum."""
        # period=1, change=20 -> (360/20)/1 = 18.0 -> clamped to 20.0
        effect = EffectColorloop(period=1, change=20)
        assert effect.fps == 20.0

        # Very fast: period=0.5, change=5 -> (360/5)/0.5 = 144.0 -> above minimum
        effect = EffectColorloop(period=0.5, change=5)
        assert effect.fps == 144.0


class TestColorloopGenerateFrame:
    """Tests for EffectColorloop.generate_frame()."""

    def test_synchronized_consistent_hue(self) -> None:
        """Test synchronized mode produces same hue across device indices."""
        effect = EffectColorloop(period=60, change=20, synchronized=True)
        effect._initial_colors = [
            HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=3500),
            HSBK(hue=180, saturation=1.0, brightness=0.8, kelvin=3500),
        ]
        effect._direction = 1

        ctx0 = FrameContext(
            elapsed_s=10.0,
            device_index=0,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )
        ctx1 = FrameContext(
            elapsed_s=10.0,
            device_index=1,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )

        colors0 = effect.generate_frame(ctx0)
        colors1 = effect.generate_frame(ctx1)

        # Synchronized mode: both devices should get same hue
        assert colors0[0].hue == colors1[0].hue

    def test_spread_offset_by_device_index(self) -> None:
        """Test spread mode offsets hue by device_index * spread."""
        effect = EffectColorloop(period=60, change=20, spread=30, synchronized=False)
        effect._initial_colors = [
            HSBK(hue=0, saturation=1.0, brightness=0.8, kelvin=3500),
            HSBK(hue=0, saturation=1.0, brightness=0.8, kelvin=3500),
        ]
        effect._direction = 1

        ctx0 = FrameContext(
            elapsed_s=0.0,
            device_index=0,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )
        ctx1 = FrameContext(
            elapsed_s=0.0,
            device_index=1,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )

        colors0 = effect.generate_frame(ctx0)
        colors1 = effect.generate_frame(ctx1)

        # Device 1 should be offset by spread (30 degrees)
        assert colors0[0].hue == 0
        assert colors1[0].hue == 30

    def test_fills_all_pixels(self) -> None:
        """Test generate_frame returns pixel_count colors."""
        effect = EffectColorloop(period=60, change=20, synchronized=True)
        effect._initial_colors = [
            HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=3500),
        ]
        effect._direction = 1

        ctx = FrameContext(
            elapsed_s=0.0,
            device_index=0,
            pixel_count=82,
            canvas_width=82,
            canvas_height=1,
        )

        colors = effect.generate_frame(ctx)
        assert len(colors) == 82
        # All pixels should have the same color
        assert all(c.hue == colors[0].hue for c in colors)

    def test_fallback_when_no_initial_colors(self) -> None:
        """Test generate_frame returns fallback when _initial_colors is empty."""
        effect = EffectColorloop()
        # Don't set _initial_colors

        ctx = FrameContext(
            elapsed_s=0.0,
            device_index=0,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )

        colors = effect.generate_frame(ctx)
        assert len(colors) == 1
        assert colors[0].brightness == 0.8

    def test_synchronized_with_fixed_brightness(self) -> None:
        """Test synchronized mode uses fixed brightness when specified."""
        effect = EffectColorloop(
            period=60, change=20, synchronized=True, brightness=0.5
        )
        effect._initial_colors = [
            HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=3500),
        ]
        effect._direction = 1

        ctx = FrameContext(
            elapsed_s=0.0,
            device_index=0,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )

        colors = effect.generate_frame(ctx)
        assert colors[0].brightness == 0.5

    def test_spread_with_fixed_brightness(self) -> None:
        """Test spread mode uses fixed brightness when specified."""
        effect = EffectColorloop(
            period=60, change=20, brightness=0.7, synchronized=False
        )
        effect._initial_colors = [
            HSBK(hue=120, saturation=1.0, brightness=0.3, kelvin=3500),
        ]
        effect._direction = 1

        ctx = FrameContext(
            elapsed_s=0.0,
            device_index=0,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )

        colors = effect.generate_frame(ctx)
        assert colors[0].brightness == 0.7

    def test_spread_with_none_brightness(self) -> None:
        """Test spread mode preserves initial brightness when brightness=None."""
        effect = EffectColorloop(
            period=60, change=20, brightness=None, synchronized=False
        )
        effect._initial_colors = [
            HSBK(hue=120, saturation=1.0, brightness=0.6, kelvin=3500),
        ]
        effect._direction = 1

        ctx = FrameContext(
            elapsed_s=0.0,
            device_index=0,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )

        colors = effect.generate_frame(ctx)
        assert colors[0].brightness == 0.6

    def test_multi_pixel_all_same_color(self) -> None:
        """Test multi-pixel devices get same color for all pixels."""
        effect = EffectColorloop(period=60, change=20, synchronized=False)
        effect._initial_colors = [
            HSBK(hue=0, saturation=1.0, brightness=0.8, kelvin=3500),
        ]
        effect._direction = 1

        ctx = FrameContext(
            elapsed_s=15.0,
            device_index=0,
            pixel_count=16,
            canvas_width=16,
            canvas_height=1,
        )

        colors = effect.generate_frame(ctx)
        assert len(colors) == 16
        # All pixels should have the same color (colorloop is single-color)
        assert all(c == colors[0] for c in colors)

    def test_hue_rotates_with_time(self) -> None:
        """Test hue changes as elapsed_s increases."""
        effect = EffectColorloop(period=60, change=20, synchronized=True)
        effect._initial_colors = [
            HSBK(hue=0, saturation=1.0, brightness=0.8, kelvin=3500),
        ]
        effect._direction = 1

        ctx_t0 = FrameContext(
            elapsed_s=0.0,
            device_index=0,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )
        ctx_t30 = FrameContext(
            elapsed_s=30.0,
            device_index=0,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )

        colors_t0 = effect.generate_frame(ctx_t0)
        colors_t30 = effect.generate_frame(ctx_t30)

        # After 30s (half period), hue should have rotated 180 degrees
        assert colors_t0[0].hue == 0
        assert colors_t30[0].hue == 180


class TestColorloopAsyncSetup:
    """Tests for EffectColorloop.async_setup()."""

    @pytest.mark.asyncio
    async def test_fetches_initial_colors(self) -> None:
        """Test async_setup fetches initial colors from participants."""
        effect = EffectColorloop(period=0.2, change=30)

        light = MagicMock()
        light.serial = "d073d5test789"
        light.get_color = AsyncMock(
            return_value=(
                HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=3500),
                100,
                200,
            )
        )

        effect.participants = [light]
        await effect.async_setup([light])

        assert len(effect._initial_colors) == 1
        assert effect._initial_colors[0].hue == 120

    @pytest.mark.asyncio
    async def test_picks_direction(self) -> None:
        """Test async_setup picks a random direction."""
        effect = EffectColorloop(period=0.2, change=30)

        light = MagicMock()
        light.serial = "d073d5test789"
        light.get_color = AsyncMock(
            return_value=(
                HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=3500),
                100,
                200,
            )
        )

        effect.participants = [light]
        await effect.async_setup([light])

        assert effect._direction in (1, -1)


def _loop(**kwargs: Any) -> EffectColorloop:
    """A colour loop whose steps are 10 degrees and one second long."""
    effect = EffectColorloop(period=36, change=10, **kwargs)
    effect._initial_colors = [
        HSBK(hue=120, saturation=0.9, brightness=0.8, kelvin=3500)
    ]
    effect._direction = 1
    return effect


def _ctx(elapsed: float) -> FrameContext:
    return FrameContext(
        elapsed_s=elapsed,
        device_index=0,
        pixel_count=1,
        canvas_width=1,
        canvas_height=1,
    )


def _light() -> MagicMock:
    light = MagicMock()
    light.serial = "d073d5000001"
    light.set_color = AsyncMock()
    light._clamp_color.side_effect = lambda color: color
    light._clamp_frame.side_effect = lambda frame: frame
    return light


def _hue_at(elapsed: float) -> tuple[int, int, int, int]:
    """The protocol colour _loop() shows at a moment."""
    return HSBK(
        hue=round(120 + elapsed * 10) % 360, saturation=0.9, brightness=0.8, kelvin=3500
    ).as_tuple()


def _slot_writer(
    *,
    shared: bool = False,
    fade: float = 0.0,
    version: int = 0,
    gated: bool = False,
    tile: object = None,
) -> MagicMock:
    writer = MagicMock(spec=AnimatorWriter)
    writer.draws_slot = True
    writer.animator = tile if tile is not None else object()
    writer.tile_shared.return_value = shared
    writer.slot_deadline.return_value = None
    writer.hold_remaining = fade
    writer.hold_version = version
    writer.tiles_sent = 0
    writer.send_frame.return_value = AnimatorStats(
        packets_sent=1, total_time_ms=0.0, gated=gated
    )
    return writer


class TestColorloopWholeLight:
    """A whole light gets one colour write per step."""

    async def test_a_light_gets_one_write_per_step(self) -> None:
        effect = _loop()
        light = _light()
        effect.participants = [light]
        writer = MagicMock()

        for elapsed in (0.0, 0.05, 0.5, 0.95):
            effect._deliver(0, writer, [_hue_at(elapsed)], _ctx(elapsed), False)
        await asyncio.sleep(0)

        light.set_color.assert_awaited_once()
        color = light.set_color.call_args.args[0]
        assert color.hue == 130
        assert light.set_color.call_args.kwargs["duration"] == 1.0
        writer.send_frame.assert_not_called()

        effect._deliver(0, writer, [_hue_at(1.25)], _ctx(1.25), False)
        await asyncio.sleep(0)

        assert light.set_color.await_count == 2
        assert light.set_color.call_args.args[0].hue == 140
        assert light.set_color.call_args.kwargs["duration"] == pytest.approx(0.75)

    async def test_a_transition_replaces_the_steps_length(self) -> None:
        effect = _loop(transition=0.25)
        light = _light()
        effect.participants = [light]

        effect._deliver(0, MagicMock(), [_hue_at(0.4)], _ctx(0.4), False)
        await asyncio.sleep(0)

        assert light.set_color.call_args.args[0].hue == 130
        assert light.set_color.call_args.kwargs["duration"] == 0.25

    async def test_a_new_step_cancels_a_write_still_in_flight(self) -> None:
        effect = _loop()
        light = _light()
        hang = asyncio.Event()

        async def slow(_color: HSBK, duration: float) -> None:
            await hang.wait()

        light.set_color = AsyncMock(side_effect=slow)
        effect.participants = [light]
        writer = MagicMock()

        effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)
        (first,) = effect._writes.values()
        await asyncio.sleep(0)
        effect._deliver(0, writer, [_hue_at(1.0)], _ctx(1.0), False)
        await asyncio.sleep(0)

        assert first.cancelled()
        assert light.set_color.await_count == 2
        hang.set()
        await asyncio.gather(*effect._writes.values())

    async def test_a_failed_write_is_logged_and_the_loop_carries_on(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        effect = _loop()
        light = _light()
        light.set_color = AsyncMock(side_effect=LifxTimeoutError("no reply"))
        effect.participants = [light]

        effect._deliver(0, MagicMock(), [_hue_at(0.0)], _ctx(0.0), False)
        await asyncio.gather(*effect._writes.values())

        assert "no reply" in caplog.text

    async def test_stopping_cancels_writes_in_flight(self) -> None:
        effect = _loop()
        light = _light()
        hang = asyncio.Event()

        async def slow(_color: HSBK, duration: float) -> None:
            await hang.wait()

        light.set_color = AsyncMock(side_effect=slow)
        effect.participants = [light]
        writer = MagicMock()
        writer.pixel_count = 1
        writer.canvas_width = 1
        writer.canvas_height = 1
        writer.wraps = False
        effect._animators = [writer]

        play = asyncio.create_task(effect.async_play())
        while not effect._writes:
            await asyncio.sleep(0.01)
        (write,) = effect._writes.values()
        effect.stop()
        await asyncio.wait_for(play, timeout=HANG_GUARD_TIMEOUT)

        assert write.cancelled()
        assert effect._writes == {}
        writer.send_frame.assert_not_called()


class TestColorloopComponent:
    """A light component's tile is written once per step unless it is shared."""

    def test_an_idle_tile_is_sent_once_per_step(self) -> None:
        effect = _loop()
        writer = _slot_writer()

        effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)
        effect._deliver(0, writer, [_hue_at(0.5)], _ctx(0.5), False)

        writer.send_frame.assert_called_once_with(
            [_hue_at(1.0)], duration_ms=1000, settled=True
        )
        assert writer.stage.call_args_list == [
            call([_hue_at(0.0)]),
            call([_hue_at(0.5)]),
        ]

    def test_a_shared_tile_only_keeps_its_slot_then_writes_once_alone(self) -> None:
        effect = _loop()
        writer = _slot_writer(shared=True)

        effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)

        writer.stage.assert_called_once_with([_hue_at(0.0)])
        writer.send_frame.assert_not_called()

        writer.tile_shared.return_value = False
        effect._deliver(0, writer, [_hue_at(0.3)], _ctx(0.3), False)

        writer.send_frame.assert_called_once_with(
            [_hue_at(1.0)], duration_ms=700, settled=True
        )

    def test_a_slot_target_is_clamped_into_the_lights_range(self) -> None:
        effect = _loop()
        effect._initial_colors = [
            HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=1500)
        ]
        light = _light()
        light._clamp_frame.side_effect = lambda frame: [
            (h, s, b, max(k, 2500)) for h, s, b, k in frame
        ]
        effect.participants = [light]
        writer = _slot_writer()

        effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)

        sent = writer.send_frame.call_args.args[0]
        assert [k for _, _, _, k in sent] == [2500]

    def test_a_held_fade_on_wifi_is_streamed(self) -> None:
        effect = _loop()
        light = _light()
        light._evidenced_connectivity.return_value = Connectivity.WIFI
        effect.participants = [light]
        writer = _slot_writer(fade=2.0)

        effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)

        writer.send_frame.assert_called_once_with([_hue_at(0.0)])

    @pytest.mark.parametrize("fade", [18.0, 20.0, 36.0])
    @pytest.mark.parametrize("direction", [1, -1])
    def test_a_long_held_fade_on_thread_is_followed_a_step_at_a_time(
        self, fade: float, direction: int
    ) -> None:
        """No write turns the hue further than one step, however long the fade.

        Half a period (18 s) and more would reverse the loop if one write
        covered the fade, since the firmware fades hue the short way round.
        """
        effect = _loop()
        effect._direction = direction
        light = _light()
        light._evidenced_connectivity.return_value = Connectivity.THREAD
        effect.participants = [light]
        writer = _slot_writer(fade=fade)

        for step in range(6):
            writer.hold_remaining = max(0.0, fade - step)
            effect._deliver(0, writer, [_hue_at(step)], _ctx(float(step)), False)

        sends = writer.send_frame.call_args_list
        assert [c.kwargs for c in sends] == [{"duration_ms": 1000, "settled": True}] * 6
        hues = [HSBK.from_protocol(LightHsbk(*c.args[0][0])).hue for c in sends]
        turns = [round((b - a) % 360) for a, b in zip(hues, hues[1:])]
        assert turns == [10 if direction == 1 else 350] * 5

    def test_a_held_fade_shorter_than_the_step_keeps_the_step(self) -> None:
        effect = _loop()
        light = _light()
        light._evidenced_connectivity.return_value = Connectivity.THREAD
        effect.participants = [light]
        writer = _slot_writer(fade=0.25)

        effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)

        writer.send_frame.assert_called_once_with(
            [_hue_at(1.0)], duration_ms=1000, settled=True
        )

    def test_a_change_to_the_held_colours_is_sent_at_once(self) -> None:
        effect = _loop()
        writer = _slot_writer()

        effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)
        writer.hold_version = 1
        effect._deliver(0, writer, [_hue_at(0.4)], _ctx(0.4), False)

        assert writer.send_frame.call_count == 2
        assert writer.send_frame.call_args.kwargs == {
            "duration_ms": 600,
            "settled": True,
        }

    def test_a_write_ends_no_later_than_another_slots_fade(self) -> None:
        effect = _loop()
        writer = _slot_writer()
        writer.slot_deadline.return_value = 0.25

        effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)
        writer.slot_deadline.return_value = None
        effect._deliver(0, writer, [_hue_at(0.2)], _ctx(0.2), False)
        effect._deliver(0, writer, [_hue_at(0.25)], _ctx(0.25), False)

        assert writer.send_frame.call_args_list == [
            call([_hue_at(0.25)], duration_ms=250, settled=True),
            call([_hue_at(1.0)], duration_ms=750, settled=True),
        ]

    def test_a_fade_ending_within_a_frame_does_not_shorten_a_write(self) -> None:
        effect = _loop()
        writer = _slot_writer()
        writer.slot_deadline.return_value = 0.01

        effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)

        writer.send_frame.assert_called_once_with(
            [_hue_at(1.0)], duration_ms=1000, settled=True
        )

    def test_a_shortened_write_keeps_a_shorter_transition(self) -> None:
        for transition, expected in ((0.1, 100), (2.0, 250)):
            effect = _loop(transition=transition)
            writer = _slot_writer()
            writer.slot_deadline.return_value = 0.25

            effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)

            writer.send_frame.assert_called_once_with(
                [_hue_at(0.25)], duration_ms=expected, settled=True
            )

    def test_a_gated_send_is_tried_again_next_frame(self) -> None:
        effect = _loop()
        writer = _slot_writer(gated=True)

        effect._deliver(0, writer, [_hue_at(0.0)], _ctx(0.0), False)
        writer.send_frame.return_value = AnimatorStats(
            packets_sent=1, total_time_ms=0.0
        )
        effect._deliver(0, writer, [_hue_at(0.05)], _ctx(0.05), False)
        effect._deliver(0, writer, [_hue_at(0.1)], _ctx(0.1), False)

        assert writer.send_frame.call_count == 2
        assert writer.stage.call_args_list == [
            call([_hue_at(0.0)]),
            call([_hue_at(0.05)]),
            call([_hue_at(0.1)]),
        ]

    def test_two_writers_on_one_tile_send_it_once_per_step(self) -> None:
        effect = _loop()
        tile = object()
        first = _slot_writer(tile=tile)
        second = _slot_writer(tile=tile)

        for elapsed in (0.0, 0.5):
            effect._deliver(0, first, [_hue_at(elapsed)], _ctx(elapsed), True)
            effect._deliver(1, second, [_hue_at(elapsed)], _ctx(elapsed), False)

        assert first.stage.call_args_list == [
            call([_hue_at(0.0)]),
            call([_hue_at(1.0)], settled=True, duration_ms=1000),
            call([_hue_at(0.5)]),
        ]
        second.send_frame.assert_called_once_with(
            [_hue_at(1.0)], duration_ms=1000, settled=True
        )


class TestColorloopLeavingWriters:
    """A participant that leaves the run takes its colour write with it."""

    async def test_dropping_a_participant_cancels_its_write(self) -> None:
        effect = _loop()
        effect._initial_colors = effect._initial_colors * 2
        hang = asyncio.Event()

        async def slow(_color: HSBK, duration: float) -> None:
            await hang.wait()

        leaving, staying = _light(), _light()
        leaving.set_color = AsyncMock(side_effect=slow)
        staying.set_color = AsyncMock(side_effect=slow)
        first, second = MagicMock(), MagicMock()
        effect.participants = [leaving, staying]
        effect._animators = [first, second]
        effect._deliver(0, first, [_hue_at(0.0)], _ctx(0.0), False)
        effect._deliver(1, second, [_hue_at(0.0)], _ctx(0.0), False)
        left, stayed = effect._writes[first], effect._writes[second]
        await asyncio.sleep(0)

        drop_participant(effect, 0)
        await asyncio.sleep(0)

        assert left.cancelled()
        assert not stayed.done()
        first.close.assert_called_once_with()
        assert effect.participants == [staying]
        hang.set()
        await stayed

    async def test_a_replaced_writer_cancels_its_write(self) -> None:
        effect = _loop()
        hang = asyncio.Event()

        async def slow(_color: HSBK, duration: float) -> None:
            await hang.wait()

        light = _light()
        light.set_color = AsyncMock(side_effect=slow)
        old = MagicMock()
        effect.participants = [light]
        effect._animators = [old]
        effect._deliver(0, old, [_hue_at(0.0)], _ctx(0.0), False)
        write = effect._writes[old]
        await asyncio.sleep(0)

        replace_writer(effect, 0, _slot_writer())
        await asyncio.sleep(0)

        assert write.cancelled()
        assert effect._writes == {}

    def test_a_writer_with_no_write_leaves_quietly(self) -> None:
        effect = _loop()

        effect._writer_closed(MagicMock())

        assert effect._writes == {}


@pytest.mark.asyncio
async def test_colorloop_from_poweroff_with_custom_brightness() -> None:
    """Test from_poweroff_hsbk with custom brightness specified."""
    effect = EffectColorloop(brightness=0.6)

    light = MagicMock()
    result = await effect.from_poweroff_hsbk(light)

    # Should return random hue with custom brightness
    assert 0 <= result.hue <= 360
    assert result.brightness == 0.6
    assert result.kelvin == KELVIN_NEUTRAL


@pytest.mark.asyncio
async def test_colorloop_is_light_compatible_with_none_capabilities() -> None:
    """Test is_light_compatible when light.capabilities is None."""
    effect = EffectColorloop()

    light = MagicMock()
    light.capabilities = None
    light.ensure_capabilities = AsyncMock()

    async def set_capabilities():
        light.capabilities = MagicMock()
        light.capabilities.has_color = True

    light.ensure_capabilities.side_effect = set_capabilities

    result = await effect.is_light_compatible(light)

    light.ensure_capabilities.assert_called_once()
    assert result is True


@pytest.mark.asyncio
async def test_colorloop_is_light_compatible_capabilities_still_none() -> None:
    """Test is_light_compatible when capabilities remain None after loading."""
    effect = EffectColorloop()

    light = MagicMock()
    light.capabilities = None
    light.ensure_capabilities = AsyncMock()

    result = await effect.is_light_compatible(light)

    assert result is False


@pytest.mark.asyncio
async def test_colorloop_is_light_compatible_capabilities_already_loaded() -> None:
    """Test is_light_compatible when capabilities are already loaded."""
    effect = EffectColorloop()

    light = MagicMock()
    light.capabilities = MagicMock()
    light.capabilities.has_color = True
    light.ensure_capabilities = AsyncMock()

    result = await effect.is_light_compatible(light)

    light.ensure_capabilities.assert_not_called()
    assert result is True


@pytest.mark.asyncio
async def test_colorloop_is_light_compatible_no_color_support() -> None:
    """Test is_light_compatible when light doesn't support color."""
    effect = EffectColorloop()

    light = MagicMock()
    light.capabilities = MagicMock()
    light.capabilities.has_color = False

    result = await effect.is_light_compatible(light)

    assert result is False


class TestColorloopPalette:
    RED = HSBK(hue=0, saturation=1.0, brightness=0.7, kelvin=3500)
    BLUE = HSBK(hue=240, saturation=1.0, brightness=0.4, kelvin=3500)

    def ctx(self, elapsed: float, device_index: int = 0) -> FrameContext:
        return FrameContext(
            elapsed_s=elapsed,
            device_index=device_index,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )

    def test_steps_through_the_palette(self) -> None:
        effect = EffectColorloop(palette=[self.RED, self.BLUE], period=2.5)
        assert effect.generate_frame(self.ctx(0.0)) == [self.RED]
        assert effect.generate_frame(self.ctx(1.25)) == [self.BLUE]
        assert effect.generate_frame(self.ctx(2.5)) == [self.RED]

    def test_spread_offsets_each_light(self) -> None:
        effect = EffectColorloop(palette=[self.RED, self.BLUE], period=2.5)
        assert effect.generate_frame(self.ctx(0.0, device_index=1)) == [self.BLUE]

    def test_synchronized_lights_share_a_colour(self) -> None:
        effect = EffectColorloop(
            palette=[self.RED, self.BLUE], period=2.5, synchronized=True
        )
        assert effect.generate_frame(self.ctx(0.0, device_index=1)) == [self.RED]

    def test_zero_spread_lights_share_a_colour(self) -> None:
        effect = EffectColorloop(palette=[self.RED, self.BLUE], period=2.5, spread=0)
        assert effect.generate_frame(self.ctx(0.0, device_index=1)) == [self.RED]

    def test_fixed_brightness_overrides_the_palette(self) -> None:
        effect = EffectColorloop(palette=[self.RED], period=1.0, brightness=0.2)
        assert effect.generate_frame(self.ctx(0.0))[0].brightness == pytest.approx(0.2)

    def test_palette_brightness_is_kept_without_an_override(self) -> None:
        effect = EffectColorloop(palette=[self.RED], period=1.0)
        assert effect.generate_frame(self.ctx(0.0))[0].brightness == pytest.approx(0.7)

    def test_empty_palette_is_refused(self) -> None:
        with pytest.raises(ValueError, match="palette"):
            EffectColorloop(palette=[])

    def test_change_is_still_validated_with_a_palette(self) -> None:
        with pytest.raises(ValueError, match="Change"):
            EffectColorloop(palette=[self.RED], change=200)

    def test_palette_step_sets_the_frame_rate(self) -> None:
        effect = EffectColorloop(palette=[self.RED, self.BLUE], period=2.5)
        assert effect._step == pytest.approx(1.25)

    def test_without_palette_behaviour_is_unchanged(self) -> None:
        assert EffectColorloop().palette is None


def _dimmed(elapsed: float, level: float) -> tuple[int, int, int, int]:
    """The protocol color _loop() shows at a moment, at a level."""
    return scale_frame([_hue_at(elapsed)], level)[0]


async def _never(_color: HSBK, duration: float) -> None:
    """A color write the light never confirms."""
    await asyncio.Event().wait()


class _Steps:
    """A color loop on one light, driven a frame at a time from _ctx(0)."""

    def __init__(self, effect: EffectColorloop, level: Level) -> None:
        self.effect = effect
        self.level = level
        self.light = _light()
        self.writer = MagicMock()
        effect.participants = [self.light]
        effect._animators = [self.writer]
        lend_levels(effect, {self.light.serial: level})

    async def play(self, start: float, end: float) -> None:
        """Deliver a frame every 50 ms from start up to, not including, end."""
        for frame in range(round(start * 20), round(end * 20)):
            # A hair slow, so rounding never puts a frame just before it is due
            elapsed = frame / 20 * (1 + 1e-9)
            level = self.level.at(elapsed)
            # As the frame loop does
            drawn = self.effect.generate_frame(_ctx(elapsed))
            self.effect._drawn_frames = {self.light.serial: (drawn, level)}
            shown = _dimmed(elapsed, level)
            self.effect._deliver(0, self.writer, [shown], _ctx(elapsed), False)
            await asyncio.sleep(0)

    @property
    def reported(self) -> tuple[int, float] | None:
        """The hue and brightness the last frame reports."""
        frame = last_frame(self.effect, self.light.serial)
        if frame is None:
            return None
        return round(frame[0].hue), pytest.approx(frame[0].brightness, abs=1e-6)

    @property
    def writes(self) -> list[tuple[int, float, float]]:
        """Each color write: its hue, brightness and duration."""
        return [
            (
                round(call.args[0].hue),
                pytest.approx(call.args[0].brightness, abs=1e-6),
                pytest.approx(call.kwargs["duration"], abs=1e-6),
            )
            for call in self.light.set_color.call_args_list
        ]


class TestColorloopLevelOnAWholeLight:
    """Each write is scaled by the level due when it ends."""

    async def test_a_steady_level_scales_each_step(self) -> None:
        steps = _Steps(_loop(), Level(0.5))

        await steps.play(0, 2)

        assert steps.writes == [(130, 0.4, 1.0), (140, 0.4, 1.0)]

    async def test_a_change_part_way_through_a_step_shows_at_once(self) -> None:
        """One short write applies it, then another carries on with the step."""
        steps = _Steps(_loop(), Level())
        await steps.play(0, 0.5)

        steps.level.change(0.5, 0.0, now=0.49)
        await steps.play(0.5, 2)

        assert steps.writes == [
            (130, 0.8, 1.0),
            (126, 0.4, 0.0),
            (130, 0.4, 0.45),
            (140, 0.4, 1.0),
        ]

    async def test_the_step_waits_until_the_light_has_a_change(self) -> None:
        """Sent sooner, it would stretch the change over the rest of the step."""
        steps = _Steps(_loop(), Level())
        await steps.play(0, 0.5)
        arrived = asyncio.Event()

        async def slow(_color: HSBK, duration: float) -> None:
            await arrived.wait()

        steps.light.set_color.side_effect = slow
        steps.level.change(0.5, 0.0, now=0.5)
        await steps.play(0.5, 0.75)
        assert steps.writes[1:] == [(126, 0.4, 0.0)]

        arrived.set()
        await asyncio.sleep(0)
        await steps.play(0.75, 1)

        assert steps.writes[2:] == [(130, 0.4, 0.25)]

    async def test_another_change_does_not_wait_for_the_last(self) -> None:
        steps = _Steps(_loop(), Level())
        await steps.play(0, 0.5)
        steps.light.set_color.side_effect = _never
        steps.level.change(0.5, 0.0, now=0.5)
        await steps.play(0.5, 0.6)

        steps.level.change(0.25, 0.0, now=0.6)
        await steps.play(0.6, 0.65)

        assert steps.writes[1:] == [(126, 0.4, 0.0), (127, 0.2, 0.0)]
        steps.effect._writer_closed(steps.writer)

    async def test_a_light_that_never_answers_still_gets_later_steps(self) -> None:
        steps = _Steps(_loop(), Level())
        await steps.play(0, 0.5)
        steps.light.set_color.side_effect = _never
        steps.level.change(0.5, 0.0, now=0.5)

        await steps.play(0.5, 2)

        assert steps.writes[1:] == [(126, 0.4, 0.0), (140, 0.4, 0.45)]
        steps.effect._writer_closed(steps.writer)

    async def test_a_fade_shorter_than_a_step_ends_on_time(self) -> None:
        steps = _Steps(_loop(), Level())
        await steps.play(0, 0.25)

        steps.level.change(0.25, 0.5, now=0.25)
        await steps.play(0.25, 2)

        assert steps.writes == [
            (130, 0.8, 1.0),
            (128, 0.2, 0.5),
            (130, 0.2, 0.25),
            (140, 0.2, 1.0),
        ]

    async def test_a_fade_longer_than_a_step_is_followed_step_by_step(self) -> None:
        steps = _Steps(_loop(), Level())
        await steps.play(0, 0.5)

        steps.level.change(0.5, 2.0, now=0.5)
        await steps.play(0.5, 4)

        assert steps.writes == [
            (130, 0.8, 1.0),
            (130, 0.8 * steps_level(0.25), 0.5),
            (140, 0.8 * steps_level(0.75), 1.0),
            (145, 0.4, 0.5),
            (150, 0.4, 0.5),
            (160, 0.4, 1.0),
        ]

    async def test_a_change_during_a_fade_replaces_it(self) -> None:
        steps = _Steps(_loop(), Level())
        await steps.play(0, 0.5)
        steps.level.change(0.25, 2.0, now=0.5)
        await steps.play(0.5, 0.75)

        steps.level.change(1.0, 0.0, now=0.74)
        await steps.play(0.75, 1)

        assert steps.writes[2:] == [(128, 0.8, 0.0), (130, 0.8, 0.2)]

    async def test_a_fade_shorter_than_a_frame_is_a_change_at_once(self) -> None:
        steps = _Steps(_loop(), Level())
        await steps.play(0, 0.5)

        steps.level.change(0.5, 0.01, now=0.5)
        await steps.play(0.5, 1)

        assert steps.writes[1:] == [(126, 0.4, 0.0), (130, 0.4, 0.45)]

    async def test_a_change_does_not_turn_a_settled_color_back(self) -> None:
        """With a short transition the step's color is reached early and held."""
        steps = _Steps(_loop(transition=0.25), Level())
        await steps.play(0, 0.5)

        steps.level.change(0.5, 0.0, now=0.5)
        await steps.play(0.5, 1.5)

        assert steps.writes == [
            (130, 0.8, 0.25),
            (130, 0.4, 0.0),
            (140, 0.4, 0.25),
        ]

    async def test_a_change_during_a_transition_does_not_lengthen_it(self) -> None:
        steps = _Steps(_loop(transition=0.5), Level())
        await steps.play(0, 0.25)

        steps.level.change(0.5, 0.0, now=0.25)
        await steps.play(0.25, 1.5)

        assert steps.writes == [
            (130, 0.8, 0.5),
            (126, 0.4, 0.0),
            (130, 0.4, 0.2),
            (140, 0.4, 0.5),
        ]

    async def test_a_late_answer_does_not_lengthen_a_transition(self) -> None:
        """The color was due before the light confirmed, so it is written at once."""
        steps = _Steps(_loop(transition=0.5), Level())
        await steps.play(0, 0.25)
        arrived = asyncio.Event()

        async def slow(_color: HSBK, duration: float) -> None:
            await arrived.wait()

        steps.light.set_color.side_effect = slow
        steps.level.change(0.5, 0.0, now=0.25)
        await steps.play(0.25, 0.6)
        assert steps.writes[1:] == [(126, 0.4, 0.0)]

        arrived.set()
        await asyncio.sleep(0)
        await steps.play(0.6, 1.5)

        assert steps.writes[2:] == [(130, 0.4, 0.0), (140, 0.4, 0.5)]

    async def test_a_fade_goes_on_while_a_settled_color_is_held(self) -> None:
        steps = _Steps(_loop(transition=0.25), Level())

        steps.level.change(0.5, 0.75, now=0.0)
        await steps.play(0, 1)

        level = 1 - 0.5 * (1 - math.cos(math.pi / 3)) / 2
        assert steps.writes == [
            (130, 0.8 * level, 0.25),
            (130, 0.4, 0.5),
        ]

    async def test_a_palette_color_holds_through_a_change(self) -> None:
        red = HSBK(0, 1.0, 0.8, 3500)
        green = HSBK(100, 1.0, 0.4, 3500)
        effect = EffectColorloop(palette=[red, green], period=2, transition=0.25)
        effect._origins = {"d073d5000001": HSBK(40, 1.0, 0.8, 3500)}
        steps = _Steps(effect, Level())
        await steps.play(0, 0.15)
        # 0.1 seconds into 0.25, from the color the light had
        assert steps.reported == (64, 0.64)
        await steps.play(0.15, 0.5)
        assert steps.reported == (100, 0.4)

        steps.level.change(0.5, 0.0, now=0.5)
        await steps.play(0.5, 0.6)
        assert steps.reported == (100, 0.2)
        await steps.play(0.6, 1)

        assert steps.reported == (100, 0.2)
        assert steps.writes == [(100, 0.4, 0.25), (100, 0.2, 0.0)]

    async def test_a_change_during_the_first_transition_keeps_its_hue_on_course(
        self,
    ) -> None:
        """The light set out from its own color, not from the palette's first."""
        red = HSBK(0, 1.0, 0.8, 3500)
        green = HSBK(100, 1.0, 0.4, 3500)
        effect = EffectColorloop(palette=[red, green], period=2, transition=0.25)
        effect._origins = {"d073d5000001": HSBK(40, 1.0, 0.8, 3500)}
        steps = _Steps(effect, Level())
        await steps.play(0, 0.1)

        steps.level.change(0.5, 0.0, now=0.1)
        await steps.play(0.1, 1)

        # 64 at 0.1 seconds, then on to 100 by the original 0.25
        assert steps.writes == [
            (100, 0.4, 0.25),
            (76, 0.56 / 2, 0.0),
            (100, 0.2, 0.1),
        ]

    async def test_a_change_before_the_first_write_does_not_jump_the_color(
        self,
    ) -> None:
        """A rotation too eases away from the color the light had."""
        effect = _loop()
        effect._origins = {"d073d5000001": HSBK(120, 0.5, 0.8, 3500)}
        steps = _Steps(effect, Level())
        steps.level.change(0.5, 0.0, now=0.0)

        await steps.play(0, 1)

        colors = [call.args[0] for call in steps.light.set_color.call_args_list]
        assert steps.writes == [(120, 0.4, 0.0), (130, 0.4, 0.95)]
        # A twentieth of the way from 0.5 to the 0.9 the effect draws
        assert [c.saturation for c in colors] == [pytest.approx(0.52), 0.9]

    async def test_a_palette_fade_is_met_part_way_between_its_colors(self) -> None:
        """The firmware is half-way from one color to the next, the short way."""
        red = HSBK(350, 1.0, 0.8, 3500)
        green = HSBK(50, 0.5, 0.4, 2500)
        steps = _Steps(EffectColorloop(palette=[red, green], period=2), Level())
        await steps.play(0, 0.25)

        steps.level.change(0.5, 0.25, now=0.25)
        await steps.play(0.25, 1)

        assert steps.writes[1:] == [(20, 0.3, 0.25), (50, 0.2, 0.5)]
        middle = steps.light.set_color.call_args_list[1].args[0]
        assert middle.saturation == pytest.approx(0.75)
        assert middle.kelvin == 3000


def steps_level(progress: float) -> float:
    """A fade from 1.0 to 0.5, part-way along the half-sine curve."""
    return 1.0 - 0.5 * (1 - math.cos(math.pi * progress)) / 2


class TestColorloopLevelOnAComponent:
    """A light component's tile is sent at the level due when each send ends."""

    def _play(
        self,
        effect: EffectColorloop,
        writers: list[MagicMock],
        levels: list[Level],
        start: float,
        end: float,
    ) -> None:
        for frame in range(round(start * 20), round(end * 20)):
            elapsed = frame / 20
            for idx, (writer, level) in enumerate(zip(writers, levels)):
                effect._deliver(
                    idx,
                    writer,
                    [_dimmed(elapsed, level.at(elapsed))],
                    _ctx(elapsed),
                    idx < len(writers) - 1,
                )

    def _set_up(
        self, *components: ComponentName, **kwargs: Any
    ) -> tuple[EffectColorloop, list[MagicMock], list[Level]]:
        effect = _loop(**kwargs)
        tile = object()
        light = _light()
        light._evidenced_connectivity.return_value = Connectivity.THREAD
        writers, levels = [], []
        for component in components:
            writer = _slot_writer(tile=tile)
            writer.component = component
            writer.whole_light = False
            writers.append(writer)
            levels.append(Level())
            lend_levels(effect, {(light.serial, component): levels[-1]})
        effect.participants = [light] * len(components)
        effect._animators = list(writers)
        for writer in writers:
            writer.shares_tile_with.side_effect = lambda _other: True
        return effect, writers, levels

    def _sends(self, writer: MagicMock) -> list[tuple[Any, int]]:
        return [
            (c.args[0][0], c.kwargs["duration_ms"])
            for c in writer.send_frame.call_args_list
        ]

    def test_a_change_part_way_through_a_step_shows_at_once(self) -> None:
        effect, writers, levels = self._set_up("uplight")
        self._play(effect, writers, levels, 0, 0.5)

        levels[0].change(0.5, 0.0, now=0.5)
        self._play(effect, writers, levels, 0.5, 1)

        # 125.5 degrees rounds to even, as the effect rounds every hue
        assert self._sends(writers[0]) == [
            (_hue_at(1.0), 1000),
            (_dimmed(0.55, 0.5), 0),
            (_dimmed(1.0, 0.5), 450),
        ]

    def test_fades_shorter_and_longer_than_a_step_end_on_time(self) -> None:
        for duration, expected in (
            (0.5, [(0.5, 0.5, 500), (1.0, 0.5, 500), (2.0, 0.5, 1000)]),
            (1.5, [(1.0, None, 1000), (1.5, 0.5, 500), (2.0, 0.5, 500)]),
        ):
            effect, writers, levels = self._set_up("uplight")
            levels[0].change(0.5, duration, now=0.0)

            self._play(effect, writers, levels, 0, 2)

            assert self._sends(writers[0]) == [
                (_dimmed(end, level if level is not None else steps_level(2 / 3)), ms)
                for end, level, ms in expected
            ]

    def test_a_change_before_the_first_send_shows_at_once(self) -> None:
        effect, writers, levels = self._set_up("uplight")
        levels[0].change(0.5, 0.0, now=0.0)

        self._play(effect, writers, levels, 0, 1)

        assert self._sends(writers[0]) == [
            (_dimmed(0.05, 0.5), 0),
            (_dimmed(1.0, 0.5), 950),
        ]

    def test_a_change_frames_have_shown_gets_no_send_of_its_own(self) -> None:
        """Another effect's frames carried it while they shared the tile."""
        effect, writers, levels = self._set_up("uplight")
        writers[0].duration_ms = 75
        writers[0].tile_shared.return_value = True
        levels[0].change(0.5, 0.0, now=0.0)
        self._play(effect, writers, levels, 0, 0.5)
        writers[0].tile_shared.return_value = False
        writers[0].tiles_sent += 1

        self._play(effect, writers, levels, 0.5, 1)

        assert self._sends(writers[0]) == [(_dimmed(1.0, 0.5), 500)]

    def test_two_components_on_one_tile_share_each_send(self) -> None:
        """One transition per tile: a fade on either shortens both."""
        effect, writers, levels = self._set_up("uplight", "downlight")
        self._play(effect, writers, levels, 0, 0.5)
        for writer in writers:
            writer.stage.reset_mock()

        levels[0].change(0.5, 0.25, now=0.5)
        self._play(effect, writers, levels, 0.5, 1)

        staged = [
            (c.args[0][0], c.kwargs["duration_ms"])
            for c in writers[0].stage.call_args_list
            if c.kwargs.get("settled")
        ]
        assert staged == [(_dimmed(0.75, 0.5), 250), (_dimmed(1.0, 0.5), 250)]
        assert self._sends(writers[1])[1:] == [
            (_hue_at(0.75), 250),
            (_hue_at(1.0), 250),
        ]

    def test_an_instant_change_does_not_wait_for_the_other_components_fade(
        self,
    ) -> None:
        """It gets a write of one frame, then the other fade carries on."""
        effect, writers, levels = self._set_up("uplight", "downlight")
        levels[0].change(0.5, 1.75, now=0.0)
        self._play(effect, writers, levels, 0, 0.5)
        for writer in writers:
            writer.stage.reset_mock()

        levels[1].change(0.5, 0.0, now=0.5)
        self._play(effect, writers, levels, 0.5, 2)

        assert self._sends(writers[1])[1:] == [
            (_dimmed(0.55, 0.5), 0),
            (_dimmed(1.0, 0.5), 450),
            (_dimmed(1.75, 0.5), 750),
            (_dimmed(2.0, 0.5), 250),
        ]
        staged = [
            (c.args[0][0], c.kwargs["duration_ms"])
            for c in writers[0].stage.call_args_list
            if c.kwargs.get("settled")
        ]
        assert staged == [
            (_dimmed(0.55, steps_level(0.55 / 1.75)), 0),
            (_dimmed(1.0, steps_level(1.0 / 1.75)), 450),
            (_dimmed(1.75, 0.5), 750),
            (_dimmed(2.0, 0.5), 250),
        ]

    def test_a_gated_change_is_tried_again(self) -> None:
        effect, writers, levels = self._set_up("uplight")
        self._play(effect, writers, levels, 0, 0.25)
        writers[0].send_frame.return_value = AnimatorStats(
            packets_sent=0, total_time_ms=0.0, gated=True
        )
        levels[0].change(0.5, 0.0, now=0.25)
        self._play(effect, writers, levels, 0.25, 0.3)

        writers[0].send_frame.return_value = AnimatorStats(
            packets_sent=1, total_time_ms=0.0
        )
        self._play(effect, writers, levels, 0.3, 1)

        assert self._sends(writers[0])[2:] == [
            (_dimmed(0.35, 0.5), 0),
            (_dimmed(1.0, 0.5), 650),
        ]

    def test_another_slots_fade_is_still_written_when_the_color_has_settled(
        self,
    ) -> None:
        """Only colorloop's own color is done: the tile's other fade is not."""
        effect, writers, levels = self._set_up("uplight", transition=0.25)
        self._play(effect, writers, levels, 0, 0.5)

        levels[0].change(0.5, 0.0, now=0.5)
        writers[0].hold_remaining = 2.0
        self._play(effect, writers, levels, 0.5, 1)

        settled = scale_frame([_hue_at(1.0)], 0.5)[0]
        assert self._sends(writers[0])[1:] == [(settled, 0), (settled, 450)]


class TestColorloopNotesWhatShows:
    """A takeover reads colors at the level each tile was last sent at."""

    def _set_up(self, **writer: Any) -> tuple[EffectColorloop, Any, ShownLevel]:
        effect = _loop()
        light = _light()
        slot = _slot_writer(**writer)
        slot.component = "uplight"
        slot.whole_light = False
        slot.duration_ms = 100
        slot.shares_tile_with.side_effect = lambda _other: True
        effect.participants = [light]
        effect._animators = [slot]
        key = (light.serial, "uplight")
        shown = ShownLevel()
        lend_levels(effect, {key: Level(0.5)}, {key: shown})
        return effect, slot, shown

    def test_a_write_shows_over_its_transition(self) -> None:
        effect, slot, shown = self._set_up()

        effect._deliver(0, slot, [_hue_at(0)], _ctx(0), False)

        assert [shown.at(now) for now in (0, 0.5, 1)] == [1.0, 0.75, 0.5]

    def test_a_gated_write_shows_nothing(self) -> None:
        effect, slot, shown = self._set_up(gated=True)

        effect._deliver(0, slot, [_hue_at(0)], _ctx(0), False)

        assert shown.at(10) == 1.0

    def test_its_own_frames_show_over_a_frames_transition(self) -> None:
        effect, slot, shown = self._set_up(fade=2.0)

        effect._deliver(0, slot, [_hue_at(0)], _ctx(0), False)

        assert [shown.at(now) for now in (0, 0.05, 0.1)] == [1.0, 0.75, 0.5]

    def test_another_effects_frames_show_once_they_are_sent(self) -> None:
        """They carry the slot, but may be held back themselves."""
        effect, slot, shown = self._set_up(shared=True)
        key = ("d073d5000001", "uplight")
        color = HSBK(120, 1.0, 0.8, 3500)
        effect._drawn_frames = {key: ([color], 0.5)}
        for elapsed in (0, 0.05):
            effect._deliver(0, slot, [_hue_at(0)], _ctx(elapsed), False)
        assert shown.at(10) == 1.0
        assert last_frame(effect, key) is None

        slot.tiles_sent += 1
        effect._deliver(0, slot, [_hue_at(0)], _ctx(0.1), False)

        assert [shown.at(now) for now in (0.05, 0.1, 0.15)] == [
            1.0,
            pytest.approx(0.75),
            0.5,
        ]
        assert last_frame(effect, key) == [color.with_brightness(0.4)]

    def test_a_frame_never_carried_does_not_hide_the_next_write(self) -> None:
        """The other effect may stop before it sends the color left for it."""
        effect, slot, _ = self._set_up(shared=True)
        key = ("d073d5000001", "uplight")
        effect._drawn_frames = {key: ([HSBK(120, 0.9, 0.8, 3500)], 0.5)}
        effect._deliver(0, slot, [_hue_at(0)], _ctx(0), False)

        def send(*_: Any, **__: Any) -> AnimatorStats:
            slot.tiles_sent += 1
            return AnimatorStats(packets_sent=1, total_time_ms=0.0)

        slot.send_frame.side_effect = send
        slot.tile_shared.return_value = False
        for elapsed in (0.0, 0.05, 0.5):
            effect._deliver(0, slot, [_hue_at(elapsed)], _ctx(elapsed), False)

        # Half-way through the step that takes it from 120 to 130
        frame = last_frame(effect, key)
        assert frame is not None
        assert frame[0].hue == pytest.approx(125)

    def test_a_frame_with_no_colors_kept_still_shows_its_level(self) -> None:
        """An effect drawn straight to protocol colors has no last frame."""
        effect, slot, shown = self._set_up(shared=True)
        effect._deliver(0, slot, [_hue_at(0)], _ctx(0), False)
        slot.tiles_sent += 1

        effect._deliver(0, slot, [_hue_at(0)], _ctx(0.1), False)

        assert shown.at(1) == 0.5
        assert last_frame(effect, ("d073d5000001", "uplight")) is None

    def test_a_participant_moved_before_its_first_write_reports_nothing(self) -> None:
        effect, _, _ = self._set_up()
        moved = ("d073d5000001", "downlight")

        effect._rename_participant(("d073d5000001", "uplight"), moved)

        assert last_frame(effect, moved) is None
        assert effect._written == {}

    def test_a_writer_without_a_participant_reports_nothing(self) -> None:
        effect, slot, _ = self._set_up()
        effect.participants = []

        effect._deliver(0, slot, [_hue_at(0)], _ctx(0), False)

        slot.send_frame.assert_called_once()
        assert last_frame(effect, ("d073d5000001", "uplight")) is None


class TestColorloopStartsFromTheLightsOwnColor:
    """The first transition sets out from what the light shows, however dim."""

    @staticmethod
    async def _set_up(
        color: HSBK, level: float = 1.0, **kwargs: Any
    ) -> tuple[EffectColorloop, _Steps]:
        effect = EffectColorloop(period=36, change=10, **kwargs)
        steps = _Steps(effect, Level(level))
        steps.light.get_color = AsyncMock(return_value=(color, 65535, ""))
        await effect.async_setup([steps.light])
        effect._direction = 1
        return effect, steps

    async def test_dimming_a_dim_light_early_does_not_brighten_it(self) -> None:
        _, steps = await self._set_up(HSBK(120, 0.9, 0.01, 3500))

        await steps.play(0, 0.05)
        assert steps.reported == (120, 0.01)
        await steps.play(0.05, 0.1)
        steps.level.change(0.5, 0.0, now=0.1)
        await steps.play(0.1, 1)

        # Three twentieths of the way from 0.01 to the 0.8 the effect draws
        assert steps.writes == [
            (130, 0.8, 1.0),
            (122, (0.01 + 0.79 * 0.15) / 2, 0.0),
            (130, 0.4, 0.85),
        ]

    async def test_a_light_that_was_off_starts_from_its_startup_color(self) -> None:
        red = HSBK(0, 1.0, 0.8, 3500)
        effect, steps = await self._set_up(HSBK(120, 0.9, 0.6, 3500), palette=[red])
        await effect._startup_color(steps.light)

        await steps.play(0, 0.05)

        assert steps.reported == (0, 0.0)

    async def test_a_light_that_cannot_be_read_starts_from_the_effects_color(
        self,
    ) -> None:
        effect = EffectColorloop(period=36, change=10, brightness=0.6)
        steps = _Steps(effect, Level())
        steps.light.get_color = AsyncMock(side_effect=LifxTimeoutError("no reply"))
        await effect.async_setup([steps.light])

        await steps.play(0, 0.05)

        hue = round(effect._initial_colors[0].hue) % 360
        assert steps.reported == (hue, 0.6)

    async def test_a_light_component_that_cannot_be_read_is_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        effect = EffectColorloop()
        light = _light()
        light.get_all_tile_colors = AsyncMock(side_effect=LifxTimeoutError("no reply"))

        await effect._read_joining([(light, "uplight")])

        assert effect._origins == {}
        assert "no reply" in caplog.text

    async def test_a_component_is_read_at_the_level_it_shows(self) -> None:
        effect = EffectColorloop()
        light = _light()
        cells = [HSBK(10, 1.0, 0.1, 3500), HSBK(200, 1.0, 0.9, 3500)]
        light.get_all_tile_colors = AsyncMock(return_value=[cells])
        light._component_positions.return_value = (0,)
        key = ("d073d5000001", "front")
        lend_levels(effect, {"d073d5000001": Level(0.5)}, {key: ShownLevel(0.5)})

        await effect._read_joining([(light, "front")])

        assert effect._origins[key].hue == pytest.approx(10)
        assert effect._origins[key].brightness == pytest.approx(0.2)

    @pytest.mark.parametrize("ring_read", [False, True])
    def test_a_starting_color_moves_and_leaves_with_its_light(
        self, ring_read: bool
    ) -> None:
        whole, ring = HSBK(10, 1.0, 0.1, 3500), HSBK(200, 1.0, 0.3, 3500)
        effect = EffectColorloop()
        key = ("d073d5000001", "front")
        effect._origins = {"d073d5000001": whole}
        if ring_read:
            effect._origins[key] = ring

        effect._rename_participant("d073d5000001", key)
        assert effect._origins == {key: ring if ring_read else whole}

        effect._forget_participant(key)
        assert effect._origins == {}


class TestColorloopKeepsTheBrightnessItFound:
    """A color read from a light shown at a level is not dimmed twice."""

    async def test_a_light_taken_over_below_full_is_read_as_full(self) -> None:
        effect = EffectColorloop()
        light = MagicMock()
        light.get_color = AsyncMock(return_value=(HSBK(10, 1, 0.06, 3500), 1, ""))
        note_setup_levels(effect, [0.1])

        await effect.async_setup([light])

        # 0.06 is a drawn 0.6 at a level of 0.1, not too dim to be seen
        assert effect._initial_colors[0].brightness == pytest.approx(0.6)

    async def test_a_color_too_dim_to_see_still_gets_the_fallback(self) -> None:
        effect = EffectColorloop()
        light = MagicMock()
        light.get_color = AsyncMock(return_value=(HSBK(10, 1, 0.01, 3500), 1, ""))
        note_setup_levels(effect, [0.5])

        await effect.async_setup([light])

        assert effect._initial_colors[0].brightness == pytest.approx(0.8)
