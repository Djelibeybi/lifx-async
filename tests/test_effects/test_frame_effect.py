"""Tests for FrameEffect and FrameContext."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from lifx.animation.animator import AnimatorStats
from lifx.color import HSBK
from lifx.effects.base import LIFXEffect
from lifx.effects.frame_effect import (
    FrameContext,
    FrameEffect,
    drop_participant,
    last_frame,
    lend_levels,
)
from lifx.effects.level import Level, ShownLevel


class ConcreteFrameEffect(FrameEffect):
    """Concrete implementation for testing."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.generate_frame_calls: list[FrameContext] = []
        self.frame_color = HSBK(hue=180, saturation=1.0, brightness=0.8, kelvin=3500)

    @property
    def name(self) -> str:
        return "test_frame_effect"

    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        self.generate_frame_calls.append(ctx)
        return [self.frame_color] * ctx.pixel_count


class TestFrameContext:
    """Tests for FrameContext dataclass."""

    def test_fields(self) -> None:
        """Test FrameContext has expected fields."""
        ctx = FrameContext(
            elapsed_s=1.5,
            device_index=2,
            pixel_count=64,
            canvas_width=8,
            canvas_height=8,
        )
        assert ctx.elapsed_s == 1.5
        assert ctx.device_index == 2
        assert ctx.pixel_count == 64
        assert ctx.canvas_width == 8
        assert ctx.canvas_height == 8

    def test_frozen(self) -> None:
        """Test FrameContext is immutable."""
        ctx = FrameContext(
            elapsed_s=1.0,
            device_index=0,
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
        )
        with pytest.raises(AttributeError):
            ctx.elapsed_s = 2.0  # type: ignore[misc]


class TestFrameEffectValidation:
    """Tests for FrameEffect parameter validation."""

    def test_invalid_fps_zero(self) -> None:
        """Test fps=0 raises ValueError."""
        with pytest.raises(ValueError, match="fps must be positive"):
            ConcreteFrameEffect(fps=0)

    def test_invalid_fps_negative(self) -> None:
        """Test negative fps raises ValueError."""
        with pytest.raises(ValueError, match="fps must be positive"):
            ConcreteFrameEffect(fps=-1.0)

    def test_invalid_duration_zero(self) -> None:
        """Test duration=0 raises ValueError."""
        with pytest.raises(ValueError, match="duration must be positive"):
            ConcreteFrameEffect(duration=0)

    def test_invalid_duration_negative(self) -> None:
        """Test negative duration raises ValueError."""
        with pytest.raises(ValueError, match="duration must be positive"):
            ConcreteFrameEffect(duration=-1.0)

    def test_valid_parameters(self) -> None:
        """Test valid parameters create effect."""
        effect = ConcreteFrameEffect(fps=10.0, duration=5.0, power_on=False)
        assert effect.fps == 10.0
        assert effect.duration == 5.0
        assert effect.power_on is False

    def test_none_duration_infinite(self) -> None:
        """Test duration=None creates infinite effect."""
        effect = ConcreteFrameEffect(duration=None)
        assert effect.duration is None


class TestFrameEffectInheritance:
    """Tests for FrameEffect class hierarchy."""

    def test_is_lifx_effect(self) -> None:
        """Test FrameEffect extends LIFXEffect."""
        effect = ConcreteFrameEffect()
        assert isinstance(effect, LIFXEffect)
        assert isinstance(effect, FrameEffect)

    def test_has_name_property(self) -> None:
        """Test FrameEffect subclass has name property."""
        effect = ConcreteFrameEffect()
        assert effect.name == "test_frame_effect"


class TestFrameEffectLoop:
    """Tests for FrameEffect frame loop."""

    @pytest.mark.asyncio
    async def test_stops_on_duration(self) -> None:
        """Test frame loop stops when duration expires."""
        effect = ConcreteFrameEffect(fps=30.0, duration=0.1)

        # Create mock animator
        animator = MagicMock()
        animator.pixel_count = 1
        animator.canvas_width = 1
        animator.canvas_height = 1
        animator.wraps = False
        animator.send_frame = MagicMock()
        effect._animators = [animator]

        # Run async_play - should stop after ~0.1s
        await asyncio.wait_for(effect.async_play(), timeout=2.0)

        # Should have called send_frame multiple times
        assert animator.send_frame.call_count > 0

    @pytest.mark.asyncio
    async def test_stops_on_stop_event(self) -> None:
        """Test frame loop stops when stop() is called."""
        effect = ConcreteFrameEffect(fps=30.0, duration=None)

        animator = MagicMock()
        animator.pixel_count = 1
        animator.canvas_width = 1
        animator.canvas_height = 1
        animator.wraps = False
        animator.send_frame = MagicMock()
        effect._animators = [animator]

        # Start in background
        task = asyncio.create_task(effect.async_play())

        await asyncio.sleep(0.05)
        effect.stop()

        await asyncio.wait_for(task, timeout=2.0)

        assert animator.send_frame.call_count > 0

    @pytest.mark.asyncio
    async def test_calls_generate_frame_with_correct_context(self) -> None:
        """Test generate_frame receives correct FrameContext per device."""
        effect = ConcreteFrameEffect(fps=30.0, duration=0.1)

        # Create two animators
        animator1 = MagicMock()
        animator1.pixel_count = 1
        animator1.canvas_width = 1
        animator1.canvas_height = 1
        animator1.wraps = False
        animator1.send_frame = MagicMock()

        animator2 = MagicMock()
        animator2.pixel_count = 82
        animator2.canvas_width = 82
        animator2.canvas_height = 1
        animator2.wraps = False
        animator2.send_frame = MagicMock()

        effect._animators = [animator1, animator2]

        await asyncio.wait_for(effect.async_play(), timeout=2.0)

        # Check that both devices got frames
        assert any(ctx.device_index == 0 for ctx in effect.generate_frame_calls)
        assert any(ctx.device_index == 1 for ctx in effect.generate_frame_calls)

        # Check device 0 (single light) context
        device0_ctxs = [c for c in effect.generate_frame_calls if c.device_index == 0]
        assert device0_ctxs[0].pixel_count == 1
        assert device0_ctxs[0].canvas_width == 1
        assert device0_ctxs[0].canvas_height == 1

        # Check device 1 (multizone) context
        device1_ctxs = [c for c in effect.generate_frame_calls if c.device_index == 1]
        assert device1_ctxs[0].pixel_count == 82
        assert device1_ctxs[0].canvas_width == 82
        assert device1_ctxs[0].canvas_height == 1

    @pytest.mark.asyncio
    async def test_converts_hsbk_to_protocol(self) -> None:
        """Test frame loop converts HSBK.as_tuple() before sending."""
        effect = ConcreteFrameEffect(fps=30.0, duration=0.05)
        effect.frame_color = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=4000)

        animator = MagicMock()
        animator.pixel_count = 1
        animator.canvas_width = 1
        animator.canvas_height = 1
        animator.wraps = False
        animator.send_frame = MagicMock()
        effect._animators = [animator]

        await asyncio.wait_for(effect.async_play(), timeout=2.0)

        # Check that send_frame was called with protocol tuples
        call_args = animator.send_frame.call_args_list[0]
        protocol_frame = call_args[0][0]
        assert isinstance(protocol_frame, list)
        assert isinstance(protocol_frame[0], tuple)
        assert len(protocol_frame[0]) == 4
        # Protocol values should be uint16 (not user-friendly floats)
        h, s, b, k = protocol_frame[0]
        assert isinstance(h, int)
        assert isinstance(s, int)
        assert isinstance(b, int)
        assert isinstance(k, int)


class TestFrameEffectAsyncSetup:
    """Tests for FrameEffect async_setup hook."""

    @pytest.mark.asyncio
    async def test_async_setup_called(self) -> None:
        """Test async_setup is a no-op by default."""
        effect = ConcreteFrameEffect()
        # Should not raise
        await effect.async_setup([])


class TestFrameEffectCloseAnimators:
    """Tests for FrameEffect close_animators method."""

    def test_close_animators(self) -> None:
        """Test close_animators closes all and clears list."""
        effect = ConcreteFrameEffect()

        animator1 = MagicMock()
        animator2 = MagicMock()
        effect._animators = [animator1, animator2]

        effect.close_animators()

        animator1.close.assert_called_once()
        animator2.close.assert_called_once()
        assert len(effect._animators) == 0

    def test_close_animators_empty(self) -> None:
        """Test close_animators with no animators is a no-op."""
        effect = ConcreteFrameEffect()
        effect._animators = []

        # Should not raise
        effect.close_animators()

        assert len(effect._animators) == 0

    def test_dropping_a_participant_closes_its_writer(self) -> None:
        """A participant leaving a run takes its writer with it."""
        effect = ConcreteFrameEffect()
        first, second = MagicMock(), MagicMock()
        effect._animators = [first, second]
        effect.participants = [MagicMock(), MagicMock()]

        drop_participant(effect, 0)

        first.close.assert_called_once()
        second.close.assert_not_called()
        assert effect._animators == [second]
        assert len(effect.participants) == 1

    def test_dropping_a_participant_after_its_writers_closed(self) -> None:
        """A run whose writers are already closed still drops the participant."""
        effect = ConcreteFrameEffect()
        effect.participants = [MagicMock(), MagicMock()]
        effect.close_animators()

        drop_participant(effect, 1)

        assert len(effect.participants) == 1


class TestGenerateProtocolFrame:
    """Tests for FrameEffect.generate_protocol_frame()."""

    def test_default_returns_protocol_tuples(self) -> None:
        """Default implementation calls generate_frame() and converts."""
        effect = ConcreteFrameEffect()
        effect.frame_color = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=4000)

        ctx = FrameContext(
            elapsed_s=1.0,
            device_index=0,
            pixel_count=4,
            canvas_width=4,
            canvas_height=1,
        )

        result = effect.generate_protocol_frame(ctx)

        assert len(result) == 4
        # All pixels should be identical protocol tuples
        for h, s, b, k in result:
            assert isinstance(h, int)
            assert isinstance(s, int)
            assert isinstance(b, int)
            assert isinstance(k, int)
            assert k == 4000  # Kelvin passes through unchanged

    def test_default_calls_generate_frame(self) -> None:
        """Default implementation delegates to generate_frame()."""
        effect = ConcreteFrameEffect()

        ctx = FrameContext(
            elapsed_s=1.0,
            device_index=0,
            pixel_count=2,
            canvas_width=2,
            canvas_height=1,
        )

        effect.generate_protocol_frame(ctx)

        # generate_frame should have been called
        assert len(effect.generate_frame_calls) == 1
        assert effect.generate_frame_calls[0] is ctx

    def test_override_bypasses_generate_frame(self) -> None:
        """Subclass override can bypass generate_frame() entirely."""

        class DirectFrameEffect(ConcreteFrameEffect):
            """Effect that overrides generate_protocol_frame directly."""

            def generate_protocol_frame(
                self, ctx: FrameContext
            ) -> list[tuple[int, int, int, int]]:
                return [(10000, 20000, 30000, 3500)] * ctx.pixel_count

        effect = DirectFrameEffect()
        ctx = FrameContext(
            elapsed_s=1.0,
            device_index=0,
            pixel_count=3,
            canvas_width=3,
            canvas_height=1,
        )

        result = effect.generate_protocol_frame(ctx)

        assert len(result) == 3
        assert result[0] == (10000, 20000, 30000, 3500)
        # generate_frame should NOT have been called
        assert len(effect.generate_frame_calls) == 0

    @pytest.mark.asyncio
    async def test_async_play_uses_protocol_frame(self) -> None:
        """Test that async_play calls generate_protocol_frame in the loop."""

        class TrackingEffect(ConcreteFrameEffect):
            """Effect that tracks protocol frame calls."""

            def __init__(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
                super().__init__(**kwargs)
                self.protocol_frame_calls: list[FrameContext] = []

            def generate_protocol_frame(
                self, ctx: FrameContext
            ) -> list[tuple[int, int, int, int]]:
                self.protocol_frame_calls.append(ctx)
                return [(0, 0, 0, 3500)] * ctx.pixel_count

        effect = TrackingEffect(fps=30.0, duration=0.05)
        animator = MagicMock()
        animator.pixel_count = 1
        animator.canvas_width = 1
        animator.canvas_height = 1
        animator.wraps = False
        animator.send_frame = MagicMock()
        effect._animators = [animator]

        await asyncio.wait_for(effect.async_play(), timeout=2.0)

        # generate_protocol_frame should have been called
        assert len(effect.protocol_frame_calls) > 0
        # generate_frame should NOT have been called (overridden)
        assert len(effect.generate_frame_calls) == 0


class TestFramesBeyondTheParticipants:
    """Animators with no participant of their own."""

    async def test_extra_animator_gets_an_unclamped_frame(self) -> None:
        light = MagicMock()
        light._clamp_frame.side_effect = lambda frame: [(0, 0, 0, 1234)] * len(frame)
        own, extra = MagicMock(), MagicMock()
        for animator in (own, extra):
            animator.pixel_count = 2
            animator.canvas_width = 2
            animator.canvas_height = 1
            animator.wraps = False
        effect = ConcreteFrameEffect(fps=30.0, duration=0.05)
        effect.participants = [light]
        effect._animators = [own, extra]

        await asyncio.wait_for(effect.async_play(), timeout=2.0)

        assert {k for *_, k in own.send_frame.call_args_list[0][0][0]} == {1234}
        assert {k for *_, k in extra.send_frame.call_args_list[0][0][0]} == {3500}


class _DirectFrameEffect(FrameEffect):
    """Overrides the protocol frame, as the faster effects do."""

    def __init__(self) -> None:
        super().__init__(power_on=False, fps=100.0)

    @property
    def name(self) -> str:
        return "direct"

    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        raise AssertionError("the protocol path is overridden")

    def generate_protocol_frame(
        self, ctx: FrameContext
    ) -> list[tuple[int, int, int, int]]:
        return [(7, 8, 60000 // (k + 1), 3500) for k in range(ctx.pixel_count)]


def _participant(serial: str) -> MagicMock:
    light = MagicMock()
    light.serial = serial
    light._clamp_frame.side_effect = lambda frame: frame
    return light


def _canvas(pixels: int) -> MagicMock:
    writer = MagicMock(pixel_count=pixels, canvas_width=pixels, canvas_height=1)
    writer.wraps = False
    writer.draws_slot = False
    writer.duration_ms = 15
    writer.send_frame.return_value = AnimatorStats(packets_sent=1, total_time_ms=0.0)
    return writer


async def _play_one_frame(effect: FrameEffect) -> None:
    play = asyncio.create_task(effect.async_play())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    effect.stop()
    await play


class TestLevels:
    """Each participant's frame is scaled by its own level."""

    async def test_an_effect_that_overrides_the_protocol_frame_is_scaled(self) -> None:
        effect = _DirectFrameEffect()
        dim, full = _canvas(3), _canvas(3)
        effect._animators = [dim, full]
        effect.participants = [_participant("a"), _participant("b")]
        lend_levels(effect, {"a": Level(0.5)})

        await _play_one_frame(effect)

        assert dim.send_frame.call_args.args[0] == [
            (7, 8, 30000, 3500),
            (7, 8, 15000, 3500),
            (7, 8, 10000, 3500),
        ]
        assert full.send_frame.call_args.args[0] == [
            (7, 8, 60000, 3500),
            (7, 8, 30000, 3500),
            (7, 8, 20000, 3500),
        ]

    async def test_a_full_level_sends_the_very_frame_drawn(self) -> None:
        frame = [(1, 2, 3, 3500)]
        effect = _DirectFrameEffect()
        effect.generate_protocol_frame = lambda _ctx: frame  # type: ignore[method-assign]
        writer = _canvas(1)
        effect._animators = [writer]
        effect.participants = [_participant("a")]
        lend_levels(effect, {"a": Level()})

        await _play_one_frame(effect)

        assert writer.send_frame.call_args.args[0] is frame

    async def test_a_participant_without_a_level_starts_up_as_drawn(self) -> None:
        """An effect performed without a Conductor has no levels."""
        effect = ConcreteFrameEffect(fps=100.0)
        color = HSBK(hue=10, saturation=1, brightness=0.8, kelvin=3500)
        effect.from_poweroff_hsbk = AsyncMock(return_value=color)

        assert await effect._startup_color(_participant("a")) is color

    async def test_a_startup_color_is_scaled_with_nothing_shown_tracked(self) -> None:
        effect = ConcreteFrameEffect(fps=100.0)
        color = HSBK(hue=10, saturation=1, brightness=0.8, kelvin=3500)
        effect.from_poweroff_hsbk = AsyncMock(return_value=color)
        lend_levels(effect, {"a": Level(0.5)})

        scaled = await effect._startup_color(_participant("a"))

        assert scaled.brightness == pytest.approx(0.4)

    async def test_the_last_frame_is_the_scaled_one(self) -> None:
        effect = ConcreteFrameEffect(fps=100.0)
        effect._animators = [_canvas(2)]
        effect.participants = [_participant("a")]
        lend_levels(effect, {"a": Level(0.25)})

        await _play_one_frame(effect)

        frame = last_frame(effect, "a")
        assert frame is not None
        assert [c.brightness for c in frame] == [pytest.approx(0.2)] * 2
        assert [c.hue for c in frame] == [180, 180]

    async def test_a_light_that_was_off_starts_at_its_level(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The startup color is the effect's own, so it is scaled too."""
        monkeypatch.setattr("lifx.effects.base.POWER_ON_SETTLE_DELAY", 0)
        effect = ConcreteFrameEffect(fps=100.0, duration=0.01)
        effect.from_poweroff_hsbk = AsyncMock(return_value=effect.frame_color)  # type: ignore[method-assign]
        light = _participant("a")
        light.get_power = AsyncMock(return_value=0)
        light.set_color = AsyncMock()
        light.set_power = AsyncMock()
        light._clamp_color.side_effect = lambda color: color
        shown = ShownLevel()
        lend_levels(effect, {"a": Level(0.5)}, {"a": shown})

        await effect.async_perform([light])

        assert light.set_color.call_args.args[0].brightness == pytest.approx(0.4)
        assert shown.at(time.monotonic()) == 0.5
