"""ColorLoop effect implementation.

This module provides the EffectColorloop class for continuous hue rotation.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import random
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, cast

from lifx.animation.animator import AnimatorWriter
from lifx.color import HSBK
from lifx.const import KELVIN_NEUTRAL
from lifx.devices.base import Connectivity
from lifx.devices.component.effect_support import component_positions
from lifx.effects.base import LIFXEffect
from lifx.effects.const import MIN_VISIBLE_BRIGHTNESS
from lifx.effects.frame_effect import (
    FrameContext,
    FrameEffect,
    keys_of,
    writer_component,
)
from lifx.effects.level import Level, scale_colors, scale_frame
from lifx.effects.models import participant_key

if TYPE_CHECKING:
    from lifx.devices.component.participant import ComponentName
    from lifx.devices.light import Light
    from lifx.effects.models import ParticipantKey

_LOGGER = logging.getLogger(__name__)


@dataclasses.dataclass
class _Schedule:
    """When a light, or a tile, is next written.

    Attributes:
        next_at: Elapsed seconds at which the last write's transition ends
            and the next write is due
        hold_version: The tile's held colours when it was last written
        streamed: True while the tile is streamed frame by frame, so the next
            step must be written as soon as the stream ends
        step: The step last written
        color_from: Elapsed seconds at which that step's color began to change
        color_to: Elapsed seconds at which that step's color is reached
        resumes: True if the last write stopped early for a level, so the
            next one takes the step's color the rest of the way
        jumped: True if the last write applied a level at once, so the light
            has to have it before the next one starts a fade
    """

    next_at: float = 0.0
    hold_version: int = -1
    streamed: bool = True
    step: int = -1
    color_from: float = 0.0
    color_to: float = 0.0
    resumes: bool = False
    jumped: bool = False


@dataclasses.dataclass
class _Written:
    """The transition a participant's last send has the light run.

    Attributes:
        start: The color the light showed as it was sent
        end: The color sent
        full_start: ``start`` as it would be at a full level
        full_end: ``end`` as it would be at a full level
        pixels: The number of pixels in the participant's frame
        sent_at: Elapsed seconds at which it was sent
        duration: Seconds the light takes to reach ``end``
    """

    start: HSBK
    end: HSBK
    full_start: HSBK
    full_end: HSBK
    pixels: int
    sent_at: float = 0.0
    duration: float = 0.0

    def at(self, elapsed_s: float) -> HSBK:
        """The color the light shows at a moment."""
        return _between(self.start, self.end, self._progress(elapsed_s))

    def full_at(self, elapsed_s: float) -> HSBK:
        """The color it would show at that moment at a full level."""
        return _between(self.full_start, self.full_end, self._progress(elapsed_s))

    def _progress(self, elapsed_s: float) -> float:
        """How far through the transition the light is, from 0 to 1."""
        if elapsed_s >= self.sent_at + self.duration:
            return 1.0
        return max(0.0, (elapsed_s - self.sent_at) / self.duration)


@dataclasses.dataclass
class _Staged:
    """A frame left in a slot for another effect's frames to carry.

    Attributes:
        tiles_sent: The Animator's count of sent frames when it was staged
        drawn: The effect's own colors, if any were kept, and their level
        level: The level the frame was scaled by
        version: The version of the participant's level
        staged_at: Elapsed seconds at which it was staged
    """

    tiles_sent: int
    drawn: tuple[list[HSBK], float] | None
    level: float
    version: int
    staged_at: float


def _between(start: HSBK, end: HSBK, progress: float) -> HSBK:
    """The color the firmware shows part-way through a transition."""
    if progress >= 1:
        return end
    turn = (end.hue - start.hue + 180) % 360 - 180  # the short way round
    return HSBK(
        hue=(start.hue + turn * progress) % 360,
        saturation=start.saturation + (end.saturation - start.saturation) * progress,
        brightness=start.brightness + (end.brightness - start.brightness) * progress,
        kelvin=round(start.kelvin + (end.kelvin - start.kelvin) * progress),
    )


def _on_thread(light: Light) -> bool:
    """Whether a light is evidenced as Thread, so it must not be streamed to."""
    return light._evidenced_connectivity() is Connectivity.THREAD


class EffectColorloop(FrameEffect):
    """Continuous color rotation effect cycling through hue spectrum.

    Perpetually cycles through hues with configurable speed, spread,
    and color constraints. Continues until stopped.

    The hue moves ``change`` degrees per step, and a full turn takes
    ``period`` seconds, so each step lasts ``period * change / 360`` seconds.
    Each light gets one colour write per step, with the step as its
    transition, and the firmware fades between them. It streams no frames,
    so it runs on Thread lights without ``enable_thread``.

    A light component of a Ceiling or Mirror shares one tile with the other
    light component, and is written the same way while colour loop has the
    tile to itself. While another effect draws on the other light component,
    that effect's frames carry colour loop's colour and colour loop sends
    nothing. While a fade the caller asked of the other light component runs,
    colour loop draws frames so the fade shows. On a Thread light it goes on
    writing once per step instead, and each write carries the other light
    component as far through its fade as it will be when the step ends, so
    the firmware follows that fade a step at a time; no write turns colour
    loop's hue further than ``change``.

    Each write is scaled by the level its participant has when the write ends,
    so the firmware follows a fading level as it follows the hue. A level that
    changes part-way through a step is written at once, with no transition, and
    a whole light confirms it before the step goes on. A fade that ends
    part-way through one gets a write that ends with it; a further write then
    takes the color the rest of the way.

    With ``palette``, it steps through those colours instead, one per step,
    each light starting one colour further on unless synchronised. With a
    palette, ``spread`` acts only as an on/off switch (zero starts every light
    on the same colour) and ``change`` is ignored.

    Attributes:
        period: Seconds per full cycle (default 60)
        change: Hue degrees to shift per step (default 20)
        spread: Hue degrees spread across devices (default 30)
        brightness: Fixed brightness, or None to preserve (default None)
        saturation_min: Minimum saturation (0.0-1.0, default 0.8)
        saturation_max: Maximum saturation (0.0-1.0, default 1.0)
        transition: Transition time of each step's write in seconds, or None
            for the step's length
        synchronized: If True, all lights show same color simultaneously (default False)

    Example:
        ```python
        # Rainbow effect with spread
        effect = EffectColorloop(period=30, change=30, spread=60)
        await conductor.start(effect, lights)

        # Synchronized colorloop - all lights same color
        effect = EffectColorloop(period=30, change=30, synchronized=True)
        await conductor.start(effect, lights)

        # Wait then stop
        await asyncio.sleep(120)
        await conductor.stop(lights)

        # Colorloop with fixed brightness
        effect = EffectColorloop(
            period=20, change=15, brightness=0.7, saturation_min=0.9
        )
        await conductor.start(effect, lights)
        ```
    """

    _streams_frames = False

    def __init__(
        self,
        power_on: bool = True,
        period: float = 60,
        change: float = 20,
        spread: float = 30,
        brightness: float | None = None,
        saturation_min: float = 0.8,
        saturation_max: float = 1.0,
        transition: float | None = None,
        synchronized: bool = False,
        palette: Sequence[HSBK] | None = None,
    ) -> None:
        """Initialize colorloop effect.

        Args:
            power_on: Power on devices if off (default True)
            period: Seconds per full cycle (default 60)
            change: Hue degrees to shift per step, more than 0 and less
                    than 180 (default 20). The firmware fades hue the short
                    way round, so a step of 180 or more would turn backwards.
            spread: Hue degrees spread across devices (default 30).
                    Ignored if synchronized=True.
            brightness: Fixed brightness, or None to preserve (default None)
            saturation_min: Minimum saturation (0.0-1.0, default 0.8)
            saturation_max: Maximum saturation (0.0-1.0, default 1.0)
            transition: Transition time of each step's write in seconds,
                        or None for the step's length (default None)
            synchronized: If True, all lights display the same color
                         simultaneously with consistent transitions. When False,
                         lights are spread across the hue spectrum based on
                         'spread' parameter (default False).
            palette: Colours to step through instead of turning the hue.
                     ``period`` is then the seconds for one pass through the
                     palette and ``change`` is ignored.

        Raises:
            ValueError: If parameters are out of valid ranges
        """
        if period <= 0:
            raise ValueError(f"Period must be positive, got {period}")
        if not (0 < change < 180):
            raise ValueError(
                f"Change must be more than 0 and less than 180 degrees, got {change}"
            )
        if not (0 <= spread <= 360):
            raise ValueError(f"Spread must be 0-360 degrees, got {spread}")
        if brightness is not None and not (0.0 <= brightness <= 1.0):
            raise ValueError(f"Brightness must be 0.0-1.0, got {brightness}")
        if not (0.0 <= saturation_min <= 1.0):
            raise ValueError(f"Saturation_min must be 0.0-1.0, got {saturation_min}")
        if not (0.0 <= saturation_max <= 1.0):
            raise ValueError(f"Saturation_max must be 0.0-1.0, got {saturation_max}")
        if saturation_min > saturation_max:
            raise ValueError(
                f"Saturation_min ({saturation_min}) must be <= "
                f"saturation_max ({saturation_max})"
            )
        if transition is not None and transition < 0:
            raise ValueError(f"Transition must be non-negative, got {transition}")

        # A light gets one write per step, but the loop still runs at 20 FPS
        # at least: it notices each step on time, and a light component that
        # shares its tile with another effect is drawn frame by frame.
        if palette is not None and not palette:
            raise ValueError("palette must contain at least one color")
        self.palette: list[HSBK] | None = list(palette) if palette is not None else None
        step = (
            period / len(self.palette)
            if self.palette is not None
            else period * change / 360.0
        )
        fps = max(20.0, 1.0 / step)

        super().__init__(power_on=power_on, fps=fps, duration=None)

        self.period = period
        self.change = change
        self.spread = spread
        self.brightness = brightness
        self.saturation_min = saturation_min
        self.saturation_max = saturation_max
        self.transition = transition
        self.synchronized = synchronized
        self._step = step

        # Runtime state (set during async_setup)
        self._initial_colors: list[HSBK] = []
        # The color each light showed before its first write, at a full level
        # and however dim. Unlike _initial_colors, it is never made brighter.
        self._origins: dict[ParticipantKey, HSBK] = {}
        self._direction: int = 1
        self._schedules: dict[object, _Schedule] = {}
        self._writes: dict[object, asyncio.Task[None]] = {}
        # What each participant's light was last sent, and what is about to be
        self._written: dict[ParticipantKey, _Written] = {}
        self._targets: dict[ParticipantKey, _Written] = {}
        # The color at a full level each participant's step set out from
        self._step_from: dict[ParticipantKey, HSBK] = {}
        self._staged: dict[object, _Staged] = {}

    @property
    def name(self) -> str:
        """Return the name of the effect.

        Returns:
            The effect name 'colorloop'
        """
        return "colorloop"

    async def async_setup(self, participants: list[Light]) -> None:
        """Fetch initial colors and pick rotation direction.

        Args:
            participants: List of lights participating in the effect
        """
        self._origins = {}
        self._initial_colors = await self._get_initial_colors(participants)
        await self._read_components(
            [
                (light, component)
                for light, writer in zip(self.participants, self._animators)
                if (component := writer_component(writer)) is not None
            ]
        )
        self._direction = random.choice([1, -1])

    async def async_play(self) -> None:
        """Run the loop, then cancel any colour write still in flight.

        A write that lands after the loop stops would overwrite the colours
        the Conductor restores.
        """
        self._schedules = {}
        self._written = {}
        self._targets = {}
        self._step_from = {}
        self._staged = {}
        try:
            await super().async_play()
        finally:
            writes = list(self._writes.values())
            self._writes.clear()
            for write in writes:
                write.cancel()
            await asyncio.gather(*writes, return_exceptions=True)

    def _deliver(
        self,
        idx: int,
        writer: Any,
        frame: list[tuple[int, int, int, int]],
        ctx: FrameContext,
        staged: bool,
    ) -> None:
        """Write the next step's colour once per step.

        Each light is written at the start of every step with the colour the
        step ends on, so the firmware does the fading. A light component's
        writer keeps its slot showing the colour of the moment, so another
        effect that starts on the tile picks up from there.

        Args:
            idx: The writer's index among the borrowed writers
            writer: The borrowed writer
            frame: This frame, drawn for the current moment
            ctx: The frame context the frame was drawn with
            staged: True if a later writer sends this writer's tile
        """
        slot = isinstance(writer, AnimatorWriter) and writer.draws_slot
        # Writers sharing a tile share one schedule: the last one sends it.
        key: object = writer.animator if slot else writer
        schedule = self._schedules.setdefault(key, _Schedule())
        if slot:
            self._note_staged_was_sent(idx, writer)
            if writer.tile_shared(self._animators):
                # Another effect's frames carry the slot.
                writer.streaming = False
                schedule.streamed = True
                writer.stage(frame)
                level = self._level(idx, writer)
                frame_key = self._frame_key(idx, writer)
                self._staged[writer] = _Staged(
                    tiles_sent=writer.tiles_sent,
                    drawn=self._drawn_frames.get(frame_key) if frame_key else None,
                    level=level.at(self._started_at + ctx.elapsed_s),
                    version=level.version,
                    staged_at=ctx.elapsed_s,
                )
                return
            # Color loop sends the tile itself from here. Its own sends must not
            # pass for another effect's frame carrying what was staged earlier.
            self._staged.pop(writer, None)
            if writer.hold_remaining > 0 and not _on_thread(self.participants[idx]):
                # Frames show the other light component's fade exactly.
                writer.streaming = True
                schedule.streamed = True
                super()._deliver(idx, writer, frame, ctx, staged)
                return
            writer.streaming = False

        now = ctx.elapsed_s
        self._report_written(idx, writer, now)
        version = writer.hold_version if slot else 0
        level = self._level(idx, writer)
        levels = self._levels_sent_with(writer) if slot else [level]
        changed = any(level.unsent for level in levels)
        if (
            not schedule.streamed
            and now < schedule.next_at
            and version == schedule.hold_version
            and not changed
        ):
            if slot:
                writer.stage(frame)
            return
        if (
            schedule.jumped
            and not changed
            and self._write_in_flight(writer)
            and now < schedule.next_at + self._step
        ):
            # The light may not have the new level yet. A fade sent now could
            # start from the old one and stretch the change over the step, and
            # would end the retries of the write that carries it.
            return

        frame_time = 1 / self.fps
        step = int(now // self._step)
        step_ends_at = (step + 1) * self._step
        ends_at = step_ends_at
        deadline = None
        if slot:
            # One transition per tile: end no later than another slot's fade,
            # then write again, so neither fade is stretched.
            deadline = writer.slot_deadline(self._animators)
            if deadline is not None and frame_time <= deadline < ends_at - now:
                ends_at = now + deadline

        same_step = step == schedule.step and not schedule.streamed
        if same_step:
            color_from, color_to = schedule.color_from, schedule.color_to
        else:
            color_from = now
            color_to = step_ends_at
            if self.transition is not None:
                color_to = now + max(self.transition, frame_time)

        # A level part-way through a fade, or changed since the last write,
        # has a write of its own: the light runs one transition at a time.
        fades = [
            fade_ends_at
            for level in levels
            if (fade_ends_at := level.ends_at - self._started_at) > now
        ]
        # One changed at once shows within a frame, whatever else is fading.
        at_once = any(
            level.unsent and level.ends_at - self._started_at <= now for level in levels
        )
        for_level = bool(fades) or at_once
        jumps = at_once or (bool(fades) and min(fades) <= now + frame_time)
        if for_level:
            level_due_at = now if at_once else min(fades)
            ends_at = min(ends_at, max(level_due_at, now + frame_time))
            if self.transition is not None and color_to > now:
                ends_at = min(ends_at, max(color_to, now + frame_time))

        duration = ends_at - now
        if self.transition is not None and not for_level:
            if schedule.resumes and step == schedule.step:
                if color_to > now:
                    duration = min(duration, color_to - now)
                elif not slot:
                    # The light confirmed its level too late to reach the color
                    # on time. A tile never waits, and this would cut short
                    # another slot's fade.
                    duration = 0.0
            elif ends_at == step_ends_at:
                duration = self.transition
            else:
                # A shortened write never runs past the fade it was shortened for.
                duration = min(self.transition, duration)

        if jumps:
            # A transition, however short, would be cut off part-way by the
            # next write if this one arrived late.
            duration = 0.0

        target = self._draw_at(ctx, step_ends_at if for_level else ends_at)
        written_key = self._frame_key(idx, writer)
        start, full_start = self._color_shown(
            idx, writer, ctx, self._draw_at(ctx, step * self._step)[0]
        )
        step_from = full_start
        if written_key is not None:
            if same_step:
                step_from = self._step_from.get(written_key, full_start)
            self._step_from[written_key] = step_from
        if for_level:
            # Part of the way from the color the light had as the step began,
            # which on the first step is its own, not one the effect drew.
            progress = (ends_at - color_from) / max(color_to - color_from, 1e-9)
            color = _between(step_from, target[0], progress)
            color = color.with_hue(round(color.hue) % 360)
            target = [color] * len(target)
        scale = level.at(self._started_at + ends_at)
        shown = self._shown_by(idx, writer)
        end = scale_colors(target[:1], scale)[0]
        written = _Written(
            start=start,
            end=end,
            full_start=full_start,
            full_end=target[0],
            pixels=ctx.pixel_count,
            sent_at=now,
            duration=duration,
        )
        if written_key is not None:
            self._targets[written_key] = written

        if slot:
            # The slot's fade starts from the colour of the moment.
            writer.stage(frame)
            target_frame = [color.as_tuple() for color in target]
            if idx < len(self.participants):
                target_frame = self.participants[idx]._clamp_frame(target_frame)
            if scale != 1.0:
                target_frame = scale_frame(target_frame, scale)
            duration_ms = round(duration * 1000)
            if staged:
                writer.stage(target_frame, settled=True, duration_ms=duration_ms)
                return
            stats = writer.send_frame(
                target_frame, duration_ms=duration_ms, settled=True
            )
            if stats.gated:
                return  # Still due: the next frame tries again
            self._note_sent(
                idx,
                writer,
                self._started_at + now,
                duration,
                self._started_at + ends_at,
            )
            for sent_idx, sent in self._sent_with(idx, writer):
                sent_key = self._frame_key(sent_idx, sent)
                if sent_key is not None and sent_key in self._targets:
                    self._written[sent_key] = self._targets[sent_key]
                    self._report_written(sent_idx, sent, now)
        else:
            sent_version = level.version
            light = self.participants[idx]

            def on_send() -> None:
                level.sent_version = sent_version
                if shown is not None:
                    shown.send(scale, duration, self._started_at + now)
                self._written[participant_key(light)] = written
                self._report_written(idx, writer, now)

            self._write_color(writer, light, end, duration, on_send)

        schedule.next_at = ends_at
        if (
            for_level
            and ends_at >= color_to
            and max(fades, default=now) <= ends_at
            and not (slot and (deadline is not None or writer.hold_remaining > 0))
        ):
            # Nothing is left to change before the next step.
            schedule.next_at = step_ends_at
        schedule.hold_version = version
        schedule.streamed = False
        schedule.step = step
        schedule.color_from = color_from
        schedule.color_to = color_to
        schedule.resumes = for_level
        schedule.jumped = jumps

    def _note_origin(
        self, light: Light, component: ComponentName | None, color: HSBK
    ) -> None:
        """Note the color a light shows before its first write.

        Args:
            light: The light
            component: The light component that shows it, or None for the
                whole light
            color: The color, as dim as the level it is shown at makes it
        """
        key = participant_key(light, component)
        # A ring of a whole-light Mirror shares the Mirror's level.
        shown = self._shown.get(key) or self._shown.get(light.serial)
        level = 1.0 if shown is None else shown.at(time.monotonic())
        self._origins[key] = scale_colors([color], 1 / level)[0]

    def _note_color_read(self, light: Light, color: HSBK) -> None:
        """Start a whole light from the color it reported."""
        self._note_origin(light, None, color)

    def _note_startup_color(self, light: Light, color: HSBK) -> None:
        """Start a light that was off from the color it powers on with."""
        self._origins[participant_key(light)] = color

    async def _read_components(
        self, members: Sequence[tuple[Light, ComponentName]]
    ) -> None:
        """Read the color each light component shows, from its own cells.

        The light's single color may be the other light component's.
        """

        async def read(light: Any, component: ComponentName) -> None:
            try:
                tile = (await light.get_all_tile_colors())[0]
                cells = [tile[i] for i in component_positions(light, component)]
                self._note_origin(light, component, HSBK.average(cells))
            except Exception as e:
                # It then starts from the color the effect draws first.
                _LOGGER.warning(
                    {
                        "class": self.__class__.__name__,
                        "method": "_read_components",
                        "action": "request",
                        "error": str(e),
                        "values": {"serial": light.serial, "component": component},
                    }
                )

        await asyncio.gather(*(read(*member) for member in members))

    async def _read_joining(
        self, members: Sequence[tuple[Light, ComponentName | None]]
    ) -> None:
        """Read the color each light about to join the run sets out from."""
        await asyncio.gather(
            self._read_components([(x, name) for x, name in members if name]),
            *(self.fetch_light_color(x) for x, name in members if name is None),
        )

    def _color_shown(
        self, idx: int, writer: object, ctx: FrameContext, unknown: HSBK
    ) -> tuple[HSBK, HSBK]:
        """The color a participant's light shows at the moment of a frame.

        Args:
            idx: The writer's index among the borrowed writers
            writer: The writer
            ctx: The participant's frame context
            unknown: The color to assume for a light that was not read

        Returns:
            The color, and what it would be at a full level
        """
        key = self._frame_key(idx, writer)
        written = self._written.get(key) if key is not None else None
        if written is not None:
            return written.at(ctx.elapsed_s), written.full_at(ctx.elapsed_s)
        # Nothing is written yet: the light still has the color setup read.
        color = self._origins.get(key, unknown) if key is not None else unknown
        shown = self._shown_by(idx, writer)
        if shown is None:
            return color, color
        level = shown.at(self._started_at + ctx.elapsed_s)
        return scale_colors([color], level)[0], color

    def _report_written(self, idx: int, writer: object, elapsed_s: float) -> None:
        """Keep the color the light has faded to as its last frame.

        Worked out from what was sent: the light fades between writes, and a
        color drawn for the moment may not be the one it is fading to.
        """
        key = self._frame_key(idx, writer)
        written = self._written.get(key) if key is not None else None
        if key is not None and written is not None:
            self._last_frames[key] = [written.at(elapsed_s)] * written.pixels
            self._last_frame_levels[key] = 1.0

    def _keep_last_frame(
        self,
        idx: int,
        writer: object,
        drawn: tuple[list[HSBK], float] | None = None,
    ) -> None:
        """Keep a sent frame, which the next write then fades on from."""
        super()._keep_last_frame(idx, writer, drawn)
        key = self._frame_key(idx, writer)
        frame = self._last_frames.get(key) if key is not None else None
        if key is not None and frame:
            color = scale_colors(frame[:1], self._last_frame_levels[key])[0]
            self._written[key] = _Written(
                start=color,
                end=color,
                full_start=frame[0],
                full_end=frame[0],
                pixels=len(frame),
            )

    def _note_staged_was_sent(self, idx: int, writer: AnimatorWriter) -> None:
        """Note a staged frame as sent, if another effect's frame carried it."""
        staged = self._staged.get(writer)
        if staged is None or writer.tiles_sent == staged.tiles_sent:
            return
        del self._staged[writer]
        self._level(idx, writer).sent_version = staged.version
        shown = self._shown_by(idx, writer)
        if shown is not None:
            sent_at = self._started_at + staged.staged_at
            shown.send(staged.level, writer.duration_ms / 1000, sent_at)
        if staged.drawn is not None:
            self._keep_last_frame(idx, writer, staged.drawn)

    def _rename_participant(self, old: object, new: object) -> None:
        """Carry what was last written over to the key it draws as now."""
        super()._rename_participant(old, new)
        written = self._written.pop(cast("ParticipantKey", old), None)
        if written is not None:
            self._written[cast("ParticipantKey", new)] = written
        origin = self._origins.pop(cast("ParticipantKey", old), None)
        if origin is not None:
            # A Mirror's ring was read by itself, which is the better reading.
            self._origins.setdefault(cast("ParticipantKey", new), origin)

    def _forget_participant(self, key: ParticipantKey) -> None:
        """Forget what was last written to a participant that left."""
        super()._forget_participant(key)
        for written_key in keys_of(key, self._written):
            del self._written[written_key]
        for origin_key in keys_of(key, self._origins):
            del self._origins[origin_key]

    def _draw_at(self, ctx: FrameContext, elapsed_s: float) -> list[HSBK]:
        """Draw a participant's colors for another moment."""
        return self.generate_frame(dataclasses.replace(ctx, elapsed_s=elapsed_s))

    def _levels_sent_with(self, writer: AnimatorWriter) -> list[Level]:
        """The level of every participant of this effect on a writer's tile."""
        return [
            self._level(idx, other)
            for idx, other in enumerate(self._animators)
            if writer.shares_tile_with(other)
        ]

    def _writer_closed(self, writer: object) -> None:
        """Cancel the colour write of a writer that left the run.

        Its light is about to be restored or handed to another effect, which
        a late write would overwrite.
        """
        self._staged.pop(writer, None)
        write = self._writes.pop(writer, None)
        if write is not None:
            write.cancel()

    def _write_in_flight(self, writer: object) -> bool:
        """Whether a whole light has yet to confirm its last color write."""
        write = self._writes.get(writer)
        return write is not None and not write.done()

    def _write_color(
        self,
        key: object,
        light: Light,
        color: HSBK,
        duration: float,
        on_send: Callable[[], None],
    ) -> None:
        """Start a light's colour write, replacing one still in flight.

        Args:
            key: The writer the light is drawn through
            light: The light to write
            color: The colour the step ends on
            duration: Transition time in seconds
            on_send: Called as the write is sent, so never for one that is
                replaced before then
        """
        previous = self._writes.pop(key, None)
        if previous is not None:
            previous.cancel()
        self._writes[key] = asyncio.create_task(
            self._set_color(light, color, duration, on_send)
        )

    async def _set_color(
        self,
        light: Light,
        color: HSBK,
        duration: float,
        on_send: Callable[[], None],
    ) -> None:
        """Write one step's colour, logging a failure; the next step retries."""
        on_send()
        try:
            await light.set_color(light._clamp_color(color), duration=duration)
        except Exception as error:
            _LOGGER.warning(
                {
                    "class": self.__class__.__name__,
                    "method": "_set_color",
                    "action": "change",
                    "error": str(error),
                    "values": {"serial": light.serial, "duration": duration},
                }
            )

    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        """Generate a frame of colors for one device.

        All pixels on a device receive the same color. For multizone/matrix
        devices that need per-pixel rainbow effects, use EffectRainbow instead.

        Args:
            ctx: Frame context with timing and layout info

        Returns:
            List of HSBK colors (length equals ctx.pixel_count)
        """
        if self.palette is not None:
            # A small epsilon keeps a step boundary from reading as the step before.
            step_index = math.floor(ctx.elapsed_s / self._step + 1e-9)
            offset = 0 if self.synchronized or not self.spread else ctx.device_index
            color = self.palette[(step_index + offset) % len(self.palette)]
            if self.brightness is not None:
                color = HSBK(
                    hue=color.hue,
                    saturation=color.saturation,
                    brightness=self.brightness,
                    kelvin=color.kelvin,
                )
            return [color] * ctx.pixel_count

        if not self._initial_colors:
            # Fallback if setup hasn't run yet
            return [
                HSBK(hue=0, saturation=1.0, brightness=0.8, kelvin=3500)
            ] * ctx.pixel_count

        # Calculate hue rotation from elapsed time
        # degrees_rotated = (elapsed / period) * 360 * direction
        degrees_rotated = (ctx.elapsed_s / self.period) * 360.0 * self._direction

        if self.synchronized:
            color = self._generate_synchronized_color(degrees_rotated)
        else:
            color = self._generate_spread_color(degrees_rotated, ctx.device_index)

        return [color] * ctx.pixel_count

    def _generate_synchronized_color(self, degrees_rotated: float) -> HSBK:
        """Generate color for synchronized mode.

        All devices get the same color based on the first light's initial hue.

        Args:
            degrees_rotated: Total degrees of hue rotation

        Returns:
            HSBK color for this frame
        """
        base_hue = self._initial_colors[0].hue if self._initial_colors else 0
        new_hue = round((base_hue + degrees_rotated) % 360)

        # Consistent saturation for synchronization
        shared_saturation = (self.saturation_min + self.saturation_max) / 2

        # Calculate shared brightness
        if self.brightness is not None:
            shared_brightness = self.brightness
        else:
            shared_brightness = sum(c.brightness for c in self._initial_colors) / len(
                self._initial_colors
            )

        # Calculate shared kelvin
        shared_kelvin = int(
            sum(c.kelvin for c in self._initial_colors) / len(self._initial_colors)
        )

        return HSBK(
            hue=new_hue,
            saturation=shared_saturation,
            brightness=shared_brightness,
            kelvin=shared_kelvin,
        )

    def _generate_spread_color(self, degrees_rotated: float, device_index: int) -> HSBK:
        """Generate color for spread mode.

        Each device gets a hue offset by device_index * spread.

        Args:
            degrees_rotated: Total degrees of hue rotation
            device_index: Index of this device in participants list

        Returns:
            HSBK color for this device's frame
        """
        # Clamp device_index to available initial colors
        color_index = min(device_index, len(self._initial_colors) - 1)

        base_hue = self._initial_colors[color_index].hue
        device_spread_offset = (device_index * self.spread) % 360
        new_hue = round((base_hue + degrees_rotated + device_spread_offset) % 360)

        # Get brightness
        if self.brightness is not None:
            brightness = self.brightness
        else:
            brightness = self._initial_colors[color_index].brightness

        # Use consistent saturation for smooth animation
        saturation = (self.saturation_min + self.saturation_max) / 2

        # Use kelvin from initial color
        kelvin = self._initial_colors[color_index].kelvin

        return HSBK(
            hue=new_hue,
            saturation=saturation,
            brightness=brightness,
            kelvin=kelvin,
        )

    async def _get_initial_colors(self, participants: list[Light]) -> list[HSBK]:
        """Get initial colors for each participant.

        Args:
            participants: List of lights to get colors from

        Returns:
            List of HSBK colors, one per participant
        """

        async def get_color_for_light(light: Light, level: float) -> HSBK:
            """Get color for a single light."""
            # Determine fallback brightness based on effect configuration
            fallback_brightness = (
                self.brightness if self.brightness is not None else 0.8
            )

            # Use base class method for consistent color fetching with brightness safety
            if level == 1.0:
                return await self.fetch_light_color(
                    light, fallback_brightness=fallback_brightness
                )
            # The light still shows the last effect's colors at its level.
            # Every write is scaled by the level again, so work out the
            # brightness at full, or the light would be dimmed twice.
            color = await self.fetch_light_color(
                light,
                fallback_brightness=fallback_brightness * level,
                min_brightness=MIN_VISIBLE_BRIGHTNESS * level,
            )
            return scale_colors([color], 1 / level)[0]

        # Fetch colors for all lights concurrently
        levels = self._setup_levels or [1.0] * len(participants)
        colors = await asyncio.gather(
            *(
                get_color_for_light(light, level)
                for light, level in zip(participants, levels)
            )
        )

        return list(colors)

    async def from_poweroff_hsbk(self, _light: Light) -> HSBK:
        """Return startup color when light is powered off.

        For colorloop, start with random hue and target brightness. With a
        ``palette``, start dark on its first colour, so no stray colour
        flashes before the first step.

        Args:
            _light: The device being powered on (unused)

        Returns:
            HSBK color to use as startup color
        """
        if self.palette is not None:
            first = self.palette[0]
            return HSBK(
                hue=first.hue,
                saturation=first.saturation,
                brightness=0.0,
                kelvin=first.kelvin,
            )
        return HSBK(
            hue=random.randint(0, 360),
            saturation=random.uniform(self.saturation_min, self.saturation_max),
            brightness=self.brightness if self.brightness is not None else 0.8,
            kelvin=KELVIN_NEUTRAL,
        )

    def inherit_prestate(self, other: LIFXEffect) -> bool:
        """Colorloop can run without reset if switching to another colorloop.

        Args:
            other: The incoming effect

        Returns:
            True if other is also EffectColorloop, False otherwise
        """
        return isinstance(other, EffectColorloop)

    async def is_light_compatible(self, light: Light) -> bool:
        """Check if light is compatible with colorloop effect.

        Colorloop requires color capability to manipulate hue/saturation.

        Args:
            light: The light device to check

        Returns:
            True if light has color support, False otherwise
        """
        # Ensure capabilities are loaded
        if light.capabilities is None:
            await light.ensure_capabilities()

        # Check if light has color support
        return light.capabilities.has_color if light.capabilities else False

    def __repr__(self) -> str:
        """String representation of colorloop effect."""
        return (
            f"EffectColorloop(period={self.period}, change={self.change}, "
            f"spread={self.spread}, brightness={self.brightness}, "
            f"synchronized={self.synchronized}, power_on={self.power_on})"
        )
