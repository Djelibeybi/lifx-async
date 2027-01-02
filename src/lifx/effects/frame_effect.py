"""Frame-based effect base class for animation-driven effects.

This module provides FrameEffect, an abstract base class for effects that
generate color frames at a fixed FPS. Frame generation is separated from
delivery: effects implement generate_frame() returning user-friendly HSBK
colors, and the base class handles conversion and dispatch via the
animation module. For performance-critical effects, generate_protocol_frame()
can be overridden to produce raw uint16 HSBK tuples directly, bypassing
HSBK object construction entirely.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from abc import abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, cast

from lifx.animation.animator import AnimatorWriter
from lifx.color import HSBK
from lifx.effects.base import LIFXEffect
from lifx.effects.level import Level, ShownLevel, scale_colors, scale_frame
from lifx.effects.models import ParticipantKey, participant_key

if TYPE_CHECKING:
    from lifx.devices.component.participant import ComponentName
    from lifx.devices.light import Light

_LOGGER = logging.getLogger(__name__)


def writer_component(writer: object) -> ComponentName | None:
    """The light component a borrowed Animator writer draws on, if any.

    Args:
        writer: One entry of a frame effect's borrowed Animators

    Returns:
        The light component's name, or None for a whole light
    """
    if not isinstance(writer, AnimatorWriter):
        return None
    return cast("ComponentName | None", writer.component)


def keys_of(
    key: ParticipantKey, kept: Iterable[ParticipantKey]
) -> list[ParticipantKey]:
    """The keys among ``kept`` that belong to one participant.

    A whole-light Mirror effect keeps a frame for each ring, under the ring's
    own key.
    """
    return [
        other
        for other in kept
        if other == key or (isinstance(other, tuple) and other[0] == key)
    ]


def writer_participant(writer: object) -> ComponentName | None:
    """The light component a borrowed writer's participant is, if any.

    A writer drawing one ring of a whole-light Mirror effect belongs to the
    whole light, so it names no light component here.

    Args:
        writer: One entry of a frame effect's borrowed Animators

    Returns:
        The light component's name, or None for a whole light
    """
    if isinstance(writer, AnimatorWriter) and writer.whole_light:
        return None
    return writer_component(writer)


def _staged_writers(writers: Sequence[object]) -> frozenset[int]:
    """Indices of writers whose frame a later writer's tile carries.

    When one effect draws on both light components of a light, both writers
    share that light's tile. Every writer but the last on each tile stages
    its frame, so each frame of the effect sends the tile once.

    Args:
        writers: A frame effect's borrowed Animators, in participant order

    Returns:
        The indices of the writers that stage instead of sending
    """
    return frozenset(
        idx
        for idx, writer in enumerate(writers)
        if isinstance(writer, AnimatorWriter)
        and any(writer.shares_tile_with(later) for later in writers[idx + 1 :])
    )


@dataclass(frozen=True)
class FrameContext:
    """Context passed to generate_frame() with timing and layout info.

    Attributes:
        elapsed_s: Seconds since effect started
        device_index: Index of this participant in the run. Both rings of a
            whole-light Mirror effect are the Mirror's one participant, so
            they share one index, and a light after the Mirror keeps the
            index it would have had beside any other light.
        pixel_count: Number of pixels (1 for light, N for zones, W*H for matrix)
        canvas_width: Width in pixels (pixel_count for 1D, W for matrix)
        canvas_height: Height in pixels (1 for 1D, H for matrix)
        wraps: True if the canvas is a ring whose last pixel sits next to its
            first (a Mirror ring), so a pattern should run on with no seam or
            end. False for every other canvas.
    """

    elapsed_s: float
    device_index: int
    pixel_count: int
    canvas_width: int
    canvas_height: int
    wraps: bool = False


class FrameEffect(LIFXEffect):
    """Abstract base class for frame-generator effects.

    Subclass this to create effects that generate color frames at a fixed
    FPS. Implement generate_frame() to return a list of HSBK colors
    matching ctx.pixel_count.

    The Conductor borrows each participant's own Animator (``light.animator``)
    and sets a writer for it on this effect before starting. The frame loop calls
    generate_protocol_frame() per device, which by default delegates to
    generate_frame() and converts the result. Performance-critical effects
    can override generate_protocol_frame() directly to skip HSBK allocation.

    An effect that simulates something across frames (heat, particles, a
    cellular automaton) names the attributes holding that simulation in
    ``participant_state``. Each participant of a run then keeps its own copy:
    before the frame loop draws a participant it swaps that participant's
    values into those attributes, so generate_frame() reads and writes them as
    usual, and drawing one participant never advances or resets another's.
    A participant's first frame starts from the values the attributes held
    when the run drew its first frame. Attributes left out of
    ``participant_state``, such as a palette or a shared clock, stay shared by
    every participant. Both rings of a whole-light Mirror effect are the
    Mirror's one participant: the loop draws one frame for them, from one
    simulation, and both rings show it.

    The brightness an effect draws is a fraction of full. Each participant
    has its own full, its level, and the loop scales what the effect drew by
    it, so an effect draws every participant the same way whatever its level.

    Attributes:
        fps: Frames per second
        duration: Effect duration in seconds, or None for infinite
        participant_state: Names of the attributes holding one participant's
            simulation

    Example:
        ```python
        class RainbowEffect(FrameEffect):
            def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
                colors = []
                for i in range(ctx.pixel_count):
                    hue = (ctx.elapsed_s * 60 + i * 10) % 360
                    colors.append(
                        HSBK(hue=hue, saturation=1.0, brightness=0.8, kelvin=3500)
                    )
                return colors
        ```
    """

    participant_state: ClassVar[tuple[str, ...]] = ()

    # Whether the effect streams frames, so a Thread light refuses it unless
    # the caller opts in. An effect that writes each light only now and then
    # sets this to False.
    _streams_frames: ClassVar[bool] = True

    def __init__(
        self,
        power_on: bool = True,
        fps: float = 30.0,
        duration: float | None = None,
    ) -> None:
        """Initialize frame effect.

        Args:
            power_on: Power on devices during effect (default True)
            fps: Frames per second (default 30.0, must be > 0)
            duration: Effect duration in seconds, or None for infinite

        Raises:
            ValueError: If fps <= 0 or duration <= 0
        """
        super().__init__(power_on=power_on)

        if fps <= 0:
            raise ValueError(f"fps must be positive, got {fps}")
        if duration is not None and duration <= 0:
            raise ValueError(f"duration must be positive, got {duration}")

        self._fps = fps
        self._duration = duration
        self._stop_event = asyncio.Event()
        self._animators: list[AnimatorWriter] = []
        self._last_frames: dict[ParticipantKey, list[HSBK]] = {}
        # What each writer drew this frame, and at which level, until it is
        # known to have been sent and becomes the last frame
        self._drawn_frames: dict[ParticipantKey, tuple[list[HSBK], float]] = {}
        # The level each last frame was sent at, where it was not full
        self._last_frame_levels: dict[ParticipantKey, float] = {}
        # Each participant's level, shared with its Conductor; one that has
        # none draws at full
        self._levels: dict[ParticipantKey, Level] = {}
        # The level each participant's light shows, shared in the same way
        self._shown: dict[ParticipantKey, ShownLevel] = {}
        # Stands in for the level of a participant that has none
        self._full_level = Level()
        # When the frame loop started, on the clock levels fade by
        self._started_at = 0.0
        # The level each light async_setup() is given shows as setup starts,
        # in the same order, so a color read from it can be told from full
        self._setup_levels: list[float] = []
        # Cache for HSBK frame from default generate_protocol_frame()
        # Allows _last_frames tracking without coupling to the loop
        self._last_generated_hsbk: list[HSBK] | None = None
        # Per-participant simulation: the attributes' starting values, the
        # participant whose values the attributes hold now, and every other
        # participant's values, set aside until it draws again
        self._fresh_state: dict[str, Any] | None = None
        self._drawing: object = None
        self._set_aside: dict[object, dict[str, Any]] = {}

    @property
    def fps(self) -> float:
        """Get frames per second."""
        return self._fps

    @property
    def duration(self) -> float | None:
        """Get effect duration in seconds, or None for infinite."""
        return self._duration

    @abstractmethod
    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        """Generate a frame of colors for one device.

        Called once per device per frame. Return a list of HSBK colors
        matching ctx.pixel_count.

        Args:
            ctx: Frame context with timing and layout info

        Returns:
            List of HSBK colors (length must equal ctx.pixel_count)
        """

    def generate_protocol_frame(
        self, ctx: FrameContext
    ) -> list[tuple[int, int, int, int]]:
        """Generate a frame of protocol-ready uint16 HSBK tuples.

        Override this in performance-critical effects to bypass HSBK object
        construction entirely. The default implementation delegates to
        generate_frame() and converts via HSBK.as_tuple().

        Note: Effects that override this method will not populate
        ``_last_frames``, so ``Conductor.get_last_frame()`` will return
        ``None`` for those effects. This is an intentional trade-off:
        the protocol-direct path skips HSBK object construction, so there
        is no HSBK frame to store for state restoration.

        Args:
            ctx: Frame context with timing and layout info

        Returns:
            List of (hue, sat, brightness, kelvin) tuples with uint16 values
        """
        frame = self.generate_frame(ctx)
        self._last_generated_hsbk = frame
        return [color.as_tuple() for color in frame]

    def _draw_as(self, key: object, current: Sequence[object]) -> None:
        """Swap in the simulation of the participant about to be drawn.

        Args:
            key: The participant about to be drawn
            current: Every participant drawn this frame, so the simulation of
                a participant that left the run is dropped
        """
        names = self.participant_state
        if not names or key == self._drawing:
            return
        if self._fresh_state is None:
            # The run's first frame: the attributes are this participant's
            self._fresh_state = {
                name: copy.deepcopy(getattr(self, name)) for name in names
            }
            self._drawing = key
            return
        self._set_aside[self._drawing] = {name: getattr(self, name) for name in names}
        if len(self._set_aside) > len(current):
            self._set_aside = {
                other: state
                for other, state in self._set_aside.items()
                if other in current
            }
        state = self._set_aside.pop(key, None)
        if state is None:
            state = copy.deepcopy(self._fresh_state)
        for name, value in state.items():
            setattr(self, name, value)
        self._drawing = key

    def _rename_participant(self, old: object, new: object) -> None:
        """Carry a participant's simulation over to the key it draws as now.

        A whole-light effect that moves onto one light component goes on
        drawing as that light component, so its simulation goes with it and
        its frames carry on rather than start again.

        Args:
            old: The key the participant drew as
            new: The key it draws as from now on
        """
        if self._drawing == old:
            self._drawing = new
        state = self._set_aside.pop(old, None)
        if state is not None:
            self._set_aside[new] = state
        level = self._levels.pop(cast("ParticipantKey", old), None)
        if level is not None:
            self._levels[cast("ParticipantKey", new)] = level
        shown = self._shown.pop(cast("ParticipantKey", old), None)
        if shown is not None:
            self._shown[cast("ParticipantKey", new)] = shown

    def _forget_participant(self, key: ParticipantKey) -> None:
        """Forget the level and last frame of a participant that left."""
        self._levels.pop(key, None)
        self._shown.pop(key, None)
        for frame_key in keys_of(key, self._last_frames):
            del self._last_frames[frame_key]
            self._last_frame_levels.pop(frame_key, None)

    async def _startup_color(self, light: Light) -> HSBK:
        """The startup color, scaled by the light's level as its frames are."""
        color = await super()._startup_color(light)
        self._note_startup_color(light, color)
        key = participant_key(light)
        level = self._levels.get(key)
        if level is None:
            return color
        now = time.monotonic()
        scale = level.at(now)
        shown = self._shown.get(key)
        if shown is not None:
            shown.send(scale, 0.0, now)
        return scale_colors([color], scale)[0]

    def _note_startup_color(self, _light: Light, _color: HSBK) -> None:
        """Hook for the color a light powers on with, at a full level."""

    async def _read_joining(
        self, _members: Sequence[tuple[Light, ComponentName | None]]
    ) -> None:
        """Hook to read participants about to join the run.

        Args:
            _members: Each light, with the light component a writer draws on
                or None for the whole light
        """

    async def async_setup(self, _participants: list[Light]) -> None:
        """Optional setup hook called before the frame loop starts.

        Override this to perform async setup like fetching initial colors
        from devices. Called after animators are created but before
        the first frame.

        Args:
            participants: List of lights participating in the effect
        """

    async def async_play(self) -> None:
        """Run the frame loop.

        Iterates animators, creates FrameContext per device, calls
        generate_protocol_frame(), and sends the resulting protocol tuples.
        The default generate_protocol_frame() delegates to generate_frame()
        and converts via HSBK.as_tuple(); subclasses can override it to
        produce protocol tuples directly for better performance.

        Runs until duration expires, stop() is called, or cancelled.
        """
        self._stop_event.clear()
        frame_interval = 1.0 / self._fps
        start_time = time.monotonic()
        self._started_at = start_time

        while not self._stop_event.is_set():
            frame_start = time.monotonic()
            elapsed_s = frame_start - start_time

            # Check duration
            if self._duration is not None and elapsed_s >= self._duration:
                break

            # Snapshot animators and participants for safe iteration
            animators = list(self._animators)
            participants = list(self.participants)
            staged = _staged_writers(animators)

            # A writer's frame is kept under its light component, its drawing
            # under its participant: both rings of a whole-light Mirror draw
            # as the Mirror, so they share its index, simulation and frame.
            frame_keys: list[object] = []
            draw_keys: list[object] = []
            for idx, animator in enumerate(animators):
                if idx < len(participants):
                    light = participants[idx]
                    frame_keys.append(
                        participant_key(light, writer_component(animator))
                    )
                    draw_keys.append(
                        participant_key(light, writer_participant(animator))
                    )
                else:
                    frame_keys.append(idx)
                    draw_keys.append(idx)
            indices = {key: index for index, key in enumerate(dict.fromkeys(draw_keys))}
            drawn: dict[
                object,
                tuple[
                    list[tuple[int, int, int, int]],
                    list[HSBK] | None,
                    FrameContext,
                    float,
                ],
            ] = {}

            self._drawn_frames = {}

            # Generate and send frames for each device
            for idx, animator in enumerate(animators):
                key = draw_keys[idx]
                if key in drawn:
                    # The other ring of a whole-light Mirror: the same frame
                    protocol_frame, hsbk, ctx, scale = drawn[key]
                else:
                    self._draw_as(key, draw_keys)
                    ctx = FrameContext(
                        elapsed_s=elapsed_s,
                        device_index=indices[key],
                        pixel_count=animator.pixel_count,
                        canvas_width=animator.canvas_width,
                        canvas_height=animator.canvas_height,
                        wraps=animator.wraps,
                    )

                    # Generate protocol-ready frame (subclasses can override
                    # generate_protocol_frame for zero-HSBK-allocation path)
                    protocol_frame = self.generate_protocol_frame(ctx)
                    if idx < len(participants):
                        # Frames are the library's own colors: clamp, not refuse
                        protocol_frame = participants[idx]._clamp_frame(protocol_frame)
                    # Scaled here, not by each effect, so every effect has
                    # levels however it draws. A full level costs nothing.
                    level = self._levels.get(cast("ParticipantKey", key))
                    scale = 1.0 if level is None else level.at(frame_start)
                    if scale != 1.0:
                        protocol_frame = scale_frame(protocol_frame, scale)
                    # Populated by the default generate_protocol_frame, None
                    # for direct overrides; always cleared so no stale frame
                    # leaks across iterations
                    hsbk = self._last_generated_hsbk
                    self._last_generated_hsbk = None
                    drawn[key] = (protocol_frame, hsbk, ctx, scale)

                # Kept as the last frame once it is sent
                if idx < len(participants) and hsbk is not None:
                    frame_key = cast("ParticipantKey", frame_keys[idx])
                    self._drawn_frames[frame_key] = (hsbk, scale)

                self._deliver(idx, animator, protocol_frame, ctx, idx in staged)

            # Sleep for remaining frame time
            frame_elapsed = time.monotonic() - frame_start
            sleep_time = max(0.0, frame_interval - frame_elapsed)
            if sleep_time > 0:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_time)
                    break  # Stop event was set
                except TimeoutError:
                    pass  # Normal - continue to next frame

    def _deliver(
        self,
        idx: int,
        writer: Any,
        frame: list[tuple[int, int, int, int]],
        ctx: FrameContext,
        staged: bool,
    ) -> None:
        """Send one participant's frame through its writer.

        A light component whose tile a later writer sends this frame only
        keeps its frame in its slot.

        Args:
            idx: The writer's index among the borrowed writers
            writer: The borrowed writer
            frame: The protocol-ready frame drawn for this participant,
                already scaled by its level
            ctx: The frame context the frame was drawn with
            staged: True if a later writer sends this writer's tile
        """
        if staged:
            cast("AnimatorWriter", writer).stage(frame)
            return
        stats = writer.send_frame(frame)
        if stats.gated:
            return
        for sent_idx, sent in self._sent_with(idx, writer):
            self._keep_last_frame(sent_idx, sent)
        if self._levels:
            now = self._started_at + ctx.elapsed_s
            self._note_sent(idx, writer, now, writer.duration_ms / 1000, now)

    def _sent_with(self, idx: int, writer: Any) -> list[tuple[int, Any]]:
        """Each of this effect's writers whose frame a send carries.

        A light component's writer sends its tile, and with it the frame of
        every other participant of this effect on the tile.
        """
        if not writer.draws_slot:
            return [(idx, writer)]
        return [
            (other_idx, other)
            for other_idx, other in enumerate(self._animators)
            if writer.shares_tile_with(other)
        ]

    def _frame_key(self, idx: int, writer: object) -> ParticipantKey | None:
        """The key a writer's last frame is kept under, if it has a light."""
        if idx >= len(self.participants):
            return None
        return participant_key(self.participants[idx], writer_component(writer))

    def _keep_last_frame(
        self,
        idx: int,
        writer: object,
        drawn: tuple[list[HSBK], float] | None = None,
    ) -> None:
        """Make a frame that was sent its participant's last frame.

        Args:
            idx: The writer's index among the borrowed writers
            writer: The writer
            drawn: The frame and its level, or None for what the writer drew
                this frame
        """
        key = self._frame_key(idx, writer)
        if key is not None and drawn is None:
            drawn = self._drawn_frames.get(key)
        if key is not None and drawn is not None:
            self._last_frames[key], self._last_frame_levels[key] = drawn

    def _level(self, idx: int, writer: object) -> Level:
        """The level of the participant a writer draws, full if it has none."""
        if idx < len(self.participants):
            level = self._levels.get(self._drawn_key(idx, writer))
            if level is not None:
                return level
        return self._full_level

    def _drawn_key(self, idx: int, writer: object) -> ParticipantKey:
        """The key of the participant a writer draws."""
        return participant_key(self.participants[idx], writer_participant(writer))

    def _shown_by(self, idx: int, writer: object) -> ShownLevel | None:
        """The level the light a writer draws on shows, if it is tracked."""
        if idx < len(self.participants):
            return self._shown.get(self._drawn_key(idx, writer))
        return None

    def _note_sent(
        self, idx: int, writer: Any, now: float, duration: float, level_at: float
    ) -> None:
        """Note the level a sent frame leaves each light it reached showing.

        Args:
            idx: The writer's index among the borrowed writers
            writer: The writer that sent the frame
            now: The moment it was sent, on ``time.monotonic()``
            duration: Seconds the frame's transition takes
            level_at: The moment whose levels the frame was scaled by
        """
        for other_idx, other in self._sent_with(idx, writer):
            level = self._level(other_idx, other)
            level.sent_version = level.version
            shown = self._shown_by(other_idx, other)
            if shown is not None:
                shown.send(level.at(level_at), duration, now)

    def _writer_closed(self, writer: object) -> None:
        """React to a participant's writer leaving the run.

        Called when a participant is dropped, or draws through a new writer,
        before its light is restored or handed on.

        Args:
            writer: The writer that was closed
        """

    def stop(self) -> None:
        """Signal the frame loop to stop."""
        self._stop_event.set()

    def close_animators(self) -> None:
        """Release every borrowed Animator and clear the list.

        Called by the Conductor during cleanup. Each light's own Animator
        stays open for its other writers.
        """
        for animator in self._animators:
            animator.close()
        self._animators.clear()


# The Conductor's seam onto a frame effect it runs: it lends the effect the
# writers it draws through, and moves or drops participants, only through
# these functions.


def borrowed_writers(effect: FrameEffect) -> list[AnimatorWriter]:
    """The writers a frame effect draws through, in participant order."""
    return list(effect._animators)


def lend_writers(effect: FrameEffect, writers: list[AnimatorWriter]) -> None:
    """Give a frame effect the writers it draws through, one per participant."""
    effect._animators = writers


def add_writers(effect: FrameEffect, writers: list[AnimatorWriter]) -> None:
    """Add writers for participants joining a running frame effect."""
    effect._animators.extend(writers)


async def read_joining(
    effect: FrameEffect, members: Sequence[tuple[Light, ComponentName | None]]
) -> None:
    """Let a running frame effect read the lights about to join it."""
    await effect._read_joining(members)


def lend_levels(
    effect: FrameEffect,
    levels: Mapping[ParticipantKey, Level],
    shown: Mapping[ParticipantKey, ShownLevel] | None = None,
) -> None:
    """Give a frame effect the level of each participant about to join it.

    Args:
        effect: The frame effect
        levels: Each participant's level
        shown: The level each participant's light shows, for the effect to
            keep up to date, or None to leave that untracked
    """
    effect._levels.update(levels)
    effect._shown.update(shown or {})


def note_setup_levels(effect: FrameEffect, levels: list[float]) -> None:
    """Tell a frame effect the levels its lights show as it sets up."""
    effect._setup_levels = levels


def drop_level(effect: FrameEffect, key: ParticipantKey) -> None:
    """Forget the level and last frame of a participant that left an effect."""
    effect._forget_participant(key)


def drop_participant(effect: FrameEffect, idx: int) -> None:
    """Remove one participant from a frame effect and close its writer."""
    if idx < len(effect._animators):
        writer = effect._animators.pop(idx)
        writer.close()
        effect._writer_closed(writer)
    del effect.participants[idx]


def replace_writer(effect: FrameEffect, idx: int, writer: AnimatorWriter) -> None:
    """Draw one participant through a new writer and close the old one."""
    old = effect._animators[idx]
    effect._animators[idx] = writer
    old.close()
    effect._writer_closed(old)


def rename_participant(effect: FrameEffect, old: object, new: object) -> None:
    """Carry a participant's simulation and level over to its new key."""
    effect._rename_participant(old, new)


def last_frame(effect: FrameEffect, key: ParticipantKey) -> list[HSBK] | None:
    """The most recent HSBK frame a frame effect sent to a participant.

    The effect's own colors are kept each frame and scaled by the level they
    were sent at only when asked for, so the frame loop builds no colors.
    """
    frame = effect._last_frames.get(key)
    level = effect._last_frame_levels.get(key, 1.0)
    if frame is None or level == 1.0:
        return frame
    return scale_colors(frame, level)
