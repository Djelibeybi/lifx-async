"""Conductor orchestrator for managing light effects.

This module provides the Conductor class that coordinates effect lifecycle
across multiple devices.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, cast

from lifx.animation.animator import AnimatorWriter
from lifx.color import HSBK
from lifx.const import MOOD_BULB_FADE_SECONDS, MOOD_BULB_STEP_SECONDS
from lifx.devices.component.effect_support import (
    component_writer,
    power_on_component,
)
from lifx.devices.component.participant import LightComponent
from lifx.devices.effect_runner import PriorState, register_effect_runner
from lifx.effects.base import LIFXEffect
from lifx.effects.colorloop import EffectColorloop
from lifx.effects.const import POWER_ON_TRANSITION_DURATION
from lifx.effects.frame_effect import (
    FrameEffect,
    add_writers,
    drop_level,
    drop_participant,
    last_frame,
    lend_levels,
    lend_writers,
    note_setup_levels,
    read_joining,
)
from lifx.effects.level import Level, ShownLevel, check_duration, check_level
from lifx.effects.models import (
    ParticipantKey,
    PreState,
    RunningEffect,
    participant_key,
)
from lifx.effects.overlap import (
    Inherited,
    OverlapRules,
    TakenComponents,
    inherit_components,
)
from lifx.effects.participants import (
    Member,
    drawn_lights,
    drawn_members,
    key_of,
    resolve,
    ring_names,
)
from lifx.effects.scroll import EffectScroll
from lifx.effects.state_manager import DeviceStateManager, prestate_at

if TYPE_CHECKING:
    from lifx.devices.component.light import ComponentMatrixLight
    from lifx.devices.component.participant import ComponentName
    from lifx.devices.light import Light
    from lifx.effects.participants import Participant

_LOGGER = logging.getLogger(__name__)

# A participant to restore: its light and light component, its prior state and
# the level last set during its run, if any. The arguments of _restore().
_Restore = tuple["Light", "ComponentName | None", PreState, "float | None"]


class Conductor(OverlapRules):
    """Central orchestrator for managing light effects across multiple devices.

    The Conductor manages the complete lifecycle of effects: capturing device
    state before effects, executing effects, and restoring state afterward.
    All effect execution is coordinated through the conductor.

    Attributes:
        _running: Dictionary mapping effect participant key to RunningEffect
        _lock: Asyncio lock for thread-safe state management

    Example:
        ```python
        conductor = Conductor()

        # Start an effect
        effect = EffectPulse(mode="blink", cycles=5)
        await conductor.start(effect, [light1, light2])

        # Check running effect
        current = conductor.effect(light1)
        if current:
            print(f"Running: {type(current).__name__}")

        # Stop effects
        await conductor.stop([light1, light2])
        ```
    """

    def __init__(self) -> None:
        """Initialize the Conductor."""
        self._state_manager = DeviceStateManager()
        self._running: dict[ParticipantKey, RunningEffect] = {}
        self._lock = asyncio.Lock()
        OverlapRules._live.add(self)

    def effect(self, light: Participant) -> LIFXEffect | None:
        """Return the effect currently running on a participant, or None if idle.

        Args:
            light: The light or light component to check

        Returns:
            Currently running LIFXEffect instance, or None

        Example:
            ```python
            current_effect = conductor.effect(light)
            if current_effect:
                print(f"Running: {type(current_effect).__name__}")
            ```
        """
        running = self._running.get(key_of(light))
        return running.effect if running else None

    def get_last_frame(self, light: Participant) -> list[HSBK] | None:
        """Return the most recent HSBK frame sent to a device, or None.

        For frame-based effects, returns the list of HSBK colors from the
        most recent generate_frame() sent to this device, scaled by its level
        as they were sent. A frame held back because the device is still busy
        is not reported. EffectColorloop writes once per step and the device
        fades in between, so its frame is the color of the moment. Returns
        None if no effect is running on the device, the effect is not
        frame-based, no frame has been sent yet, or the effect overrides
        generate_protocol_frame() directly (bypassing HSBK construction).

        Args:
            light: The light or light component to query

        Returns:
            List of HSBK colors from the last frame, or None

        Example:
            ```python
            frame = conductor.get_last_frame(light)
            if frame:
                avg_brightness = sum(c.brightness for c in frame) / len(frame)
                print(f"Average brightness: {avg_brightness:.1%}")
            ```
        """
        key = key_of(light)
        running = self._running.get(key)
        if not running:
            return None

        effect = running.effect
        if not isinstance(effect, FrameEffect):
            return None
        frame = last_frame(effect, key)
        rings = ring_names(light)
        if frame is None and rings:
            # A whole-light Mirror effect draws each ring through a writer:
            # its frame is every ring's frame in turn, as the effect drew it.
            frames = [
                last_frame(effect, participant_key(cast("Light", light), ring))
                for ring in rings
            ]
            whole: list[HSBK] = []
            for ring_frame in frames:
                if ring_frame is None:
                    return None
                whole.extend(ring_frame)
            return whole
        return frame

    def brightness(self, light: Participant) -> float | None:
        """Return a participant's brightness level now, or None if it has none.

        The level is what counts as full brightness for the participant: each
        brightness its effect draws is multiplied by it. During a fade it is
        the level at this moment.

        Args:
            light: The light or light component to query

        Returns:
            The level, more than 0 and at most 1, or None if no effect that
            draws frames runs on the participant itself

        Example:
            ```python
            await conductor.set_brightness(light, 0.3)
            print(conductor.brightness(light))  # 0.3
            ```
        """
        running = self._running.get(key_of(light))
        if running is None or not isinstance(running.effect, FrameEffect):
            return None
        return running.level.at(time.monotonic())

    async def set_brightness(
        self, light: Participant, brightness: float, duration: float = 0.0
    ) -> None:
        """Set one participant's brightness level while its effect runs.

        The effect carries on, and so do its other participants. Zones and
        pixels keep their brightness relative to each other. A fade starts
        from the level at this moment, so changing it part-way does not make
        the light jump.

        When the effect ends, the participant's original colors come back
        with the brightest of them at the last level set here, or at the
        level a fade was heading for.

        Returns once the change is set up, without waiting for a fade.

        Args:
            light: The light or light component to change. It must itself be
                a participant of an effect that draws frames on this
                Conductor: a light component a whole-light effect draws on
                is not one.
            brightness: The level, more than 0 and at most 1
            duration: Seconds to fade over (default 0.0, from the next frame)

        Raises:
            ValueError: If ``brightness`` or ``duration`` is out of range
            RuntimeError: If no effect that draws frames runs on the
                participant itself on this Conductor

        Example:
            ```python
            await conductor.set_brightness(light, 0.3)
            await conductor.set_brightness(light, 0.8, duration=5)
            ```
        """
        check_level(brightness)
        check_duration(duration)
        # Under the lock, so the change never lands on a run being replaced
        # or restored and then quietly disappears.
        async with self._lock:
            running = self._running.get(key_of(light))
            if running is None or not isinstance(running.effect, FrameEffect):
                raise RuntimeError(
                    f"{light!r} runs no effect that draws frames on this Conductor, "
                    "so it has no brightness level to set"
                )
            running.level.change(float(brightness), duration, time.monotonic())
            running.restore_brightness = float(brightness)

    async def start(
        self,
        effect: LIFXEffect,
        participants: Sequence[Participant],
        *,
        enable_thread: bool = False,
        brightness: float | Sequence[float] | None = None,
    ) -> None:
        """Start an effect on one or more lights or light components.

        Captures current light state, powers on if needed, and launches
        the effect. State is automatically restored when effect completes
        or stop() is called.

        A light component, such as ``ceiling.downlight``, takes part only in
        effects that draw frames; any other effect leaves it out. A whole
        light replaces the effects on its light components and inherits each
        one's original prior state; a light component moves a whole-light
        effect on its light onto the other light component.

        An effect that draws frames streams them to every participant, and
        a Thread mesh is not built for that traffic. If any participant's
        light is evidenced as Thread, by its own replies or an mDNS record,
        the whole start is refused before anything is captured or changed,
        unless ``enable_thread`` is True. A light not yet heard from is not
        refused. An effect that streams no frames, such as EffectPulse or
        EffectColorloop, is never refused.

        ``brightness`` gives each participant its level: what counts as full
        brightness for it while the effect runs. Change one later with
        ``set_brightness()``. A starting level does not change what stopping
        the effect restores.

        Args:
            effect: The effect instance to execute
            participants: Lights and light components to apply effect to
            enable_thread: Stream frames to lights evidenced as Thread
                anyway. Off by default.
            brightness: One level for every participant, or one for each in
                the same order, each more than 0 and at most 1. By default a
                participant keeps the level of the effect this one replaces
                on it, and any other starts at 1.0.

        Raises:
            ValueError: If a level is out of range, the number of levels is
                not the number of participants, or the effect draws no frames
                and so has no levels
            LifxTimeoutError: If light state capture times out
            LifxDeviceNotFoundError: If light becomes unreachable
            LifxUnsupportedCommandError: If the effect draws frames, a
                participant's light is evidenced as Thread and
                ``enable_thread`` is False

        Example:
            ```python
            # Start pulse effect on all lights
            effect = EffectPulse(mode="breathe", cycles=3)
            await conductor.start(effect, group.lights)

            # Two lights in one run, each at its own brightness
            await conductor.start(
                EffectAurora(), [light1, light2], brightness=[0.4, 0.9]
            )
            ```
        """
        await self._start(
            effect,
            participants,
            enable_thread=enable_thread,
            supplied={},
            ends_paint=True,
            levels=_levels_by_key(effect, participants, brightness),
        )

    async def _start(
        self,
        effect: LIFXEffect,
        participants: Sequence[Participant],
        *,
        enable_thread: bool,
        supplied: Mapping[ParticipantKey, PreState],
        ends_paint: bool = False,
        levels: Mapping[ParticipantKey, float] | None = None,
    ) -> None:
        """Start an effect, as ``start()`` does, with supplied prior states.

        A participant that inherits no prior state from a run it is already
        part of takes its supplied one, if any, rather than a capture now.
        A mood animation supplies the state it captured before painting, so
        nothing is read back mid-fade.

        Args:
            effect: The effect instance to execute
            participants: Lights and light components to apply effect to
            enable_thread: Stream frames to lights evidenced as Thread anyway
            supplied: Prior states by participant key
            ends_paint: Forget the theme or mood each taking-part light
                remembers, before the effect's first frame. A mood
                animation sets its own record, so it leaves this off.
            levels: The levels the caller asked for, by participant key
        """
        _refuse_thread_frames(
            effect, participants, "Conductor.start()", enable_thread=enable_thread
        )

        # Filter participants based on effect requirements
        filtered_participants = await self._filter_compatible_lights(
            effect, participants
        )

        if not filtered_participants:
            _LOGGER.warning(
                {
                    "class": self.__class__.__name__,
                    "method": "start",
                    "action": "filter",
                    "values": {
                        "effect": type(effect).__name__,
                        "total_participants": len(participants),
                        "compatible_participants": 0,
                    },
                }
            )
            return

        if ends_paint:
            for participant in filtered_participants:
                resolve(participant)[0]._clear_paint_record()

        async with self._keeping_colors(filtered_participants):
            await self._take_over_and_start(
                effect, filtered_participants, supplied, levels or {}
            )

    async def _take_over_and_start(
        self,
        effect: LIFXEffect,
        filtered_participants: list[Participant],
        supplied: Mapping[ParticipantKey, PreState],
        asked: Mapping[ParticipantKey, float],
    ) -> None:
        """Start an effect on compatible participants, over what they run.

        Args:
            effect: The effect instance to execute
            filtered_participants: The compatible lights and light components
            supplied: Prior states by participant key; see ``_start()``
            asked: The levels the caller asked for, by participant key
        """
        # Newest wins: stop whatever each participant already runs, with no
        # restore in between, before this effect captures or inherits.
        inherited, components = await self._take_over(effect, filtered_participants)

        async with self._lock:
            # Set conductor reference in effect
            effect.conductor = self
            members = [resolve(p) for p in filtered_participants]
            lights = [light for light, _ in members]

            # Capture prestates in parallel for participants that inherit none
            prestates: dict[ParticipantKey, PreState] = {}
            to_capture: list[tuple[ParticipantKey, Light]] = []
            for light, component in members:
                key = participant_key(light, component)
                if key in inherited:
                    prestates[key] = inherited[key].prestate
                elif key in supplied:
                    prestates[key] = supplied[key]
                else:
                    to_capture.append((key, light))

            if to_capture:

                async def capture_and_log(device: Light) -> PreState:
                    prestate = await self._state_manager.capture_state(device)
                    _LOGGER.debug(
                        {
                            "class": self.__class__.__name__,
                            "method": "start",
                            "action": "capture",
                            "values": {
                                "serial": device.serial,
                                "power": prestate.power,
                                "color": {
                                    "hue": prestate.color.hue,
                                    "saturation": prestate.color.saturation,
                                    "brightness": prestate.color.brightness,
                                    "kelvin": prestate.color.kelvin,
                                },
                                "has_zones": prestate.zone_colors is not None,
                            },
                        }
                    )
                    return prestate

                captured = await asyncio.gather(
                    *(capture_and_log(light) for _, light in to_capture)
                )
                prestates.update(zip((key for key, _ in to_capture), captured))
            inherit_components(prestates, components)
            levels = {key: _level_for(key, asked, inherited) for key in prestates}
            shown = {
                key: inherited[key].shown if key in inherited else ShownLevel()
                for key in prestates
            }

            # Set up animators for frame-based effects
            if isinstance(effect, FrameEffect):
                # Set participants early so async_setup() can access them
                # (async_perform() sets this too but runs in a background task).
                # A whole-light Mirror draws through a writer for each ring,
                # but setup sees each participant once, in index order.
                setup = lights
                lights = drawn_lights(effect, filtered_participants)
                effect.participants = lights
                await self._power_on_components(effect, filtered_participants)
                animators = await self._create_animators(effect, filtered_participants)
                lend_writers(effect, animators)
                lend_levels(effect, levels, shown)
                note_setup_levels(
                    effect,
                    [
                        shown[participant_key(*member)].at(time.monotonic())
                        for member in members
                    ],
                )
                try:
                    await effect.async_setup(setup)
                except BaseException:
                    # As in _create_animators(): the run never starts.
                    effect.close_animators()
                    raise

            # Create background task for the effect
            task = asyncio.create_task(self._run_effect_with_cleanup(effect, lights))

            # Register running effects for all participants
            for light, component in members:
                key = participant_key(light, component)
                self._running[key] = RunningEffect(
                    effect=effect,
                    prestate=prestates[key],
                    task=task,
                    level=levels[key],
                    restore_brightness=_owed(key, inherited),
                    shown=shown[key],
                )

    async def stop(self, lights: Sequence[Participant]) -> None:
        """Stop effects and restore light state.

        Halts any running effects on the specified lights or light
        components and restores them to their pre-effect state (power,
        colour, zones). A light also stops the effects on its light
        components in this Conductor, including a whole-light effect that
        moved onto one; a light component stops only its own effect. Any
        other participants of the same run carry on: the run ends only when
        its last participant stops.

        A participant whose level ``set_brightness()`` changed gets its
        original colors back with the brightest of them at the last level
        set, even if a fade had not reached it yet.

        Args:
            lights: Lights and light components to stop

        Example:
            ```python
            # Stop all lights
            await conductor.stop(group.lights)

            # Stop specific lights
            await conductor.stop([light1, light2])
            ```
        """
        await self._remove(self._members_of(lights), restore_state=True)

    def _members_of(self, participants: Sequence[Participant]) -> list[Member]:
        """Each participant, and for a whole light its light components here.

        Stopping or removing a light covers every effect on it in this
        Conductor, including one on either light component, such as a
        whole-light effect that moved onto one. A light component covers only
        itself.

        Args:
            participants: The lights and light components to stop or remove

        Returns:
            Each light and light component to stop or remove
        """
        members: list[Member] = []
        for participant in participants:
            light, component = resolve(participant)
            members.append((light, component))
            if component is None:
                members.extend(
                    (light, key[1])
                    for key in self._running
                    if isinstance(key, tuple) and key[0] == light.serial
                )
        return members

    async def add_lights(
        self,
        effect: LIFXEffect,
        lights: Sequence[Participant],
        *,
        enable_thread: bool = False,
        brightness: float | Sequence[float] | None = None,
    ) -> None:
        """Add lights or light components to a running effect without restarting it.

        Captures state, creates animators (for FrameEffects), and registers
        them as participants of the already-running effect. Participants
        that are already running this effect or are incompatible are skipped.

        As in ``start()``, a light evidenced as Thread refuses the whole
        addition of a frame-drawing effect, before anything is captured or
        changed, unless ``enable_thread`` is True.

        Args:
            effect: The effect to add participants to (must already be running)
            lights: Lights and light components to add
            enable_thread: Stream frames to lights evidenced as Thread
                anyway. Off by default.
            brightness: One level for every light added, or one for each in
                the same order, as in ``start()``. A participant that is
                already running this effect is skipped and keeps its level;
                use ``set_brightness()`` to change it.

        Raises:
            ValueError: If ``brightness`` is refused, as in ``start()``
            LifxUnsupportedCommandError: If the effect draws frames, a light
                is evidenced as Thread and ``enable_thread`` is False

        Example:
            ```python
            # Add a new light to an already-running effect
            await conductor.add_lights(effect, [new_light])
            ```
        """
        levels = _levels_by_key(effect, lights, brightness)
        _refuse_thread_frames(
            effect, lights, "Conductor.add_lights()", enable_thread=enable_thread
        )

        # Filter compatible lights
        compatible = await self._filter_compatible_lights(effect, lights)
        if not compatible:
            return

        async with self._keeping_colors(compatible):
            await self._take_over_and_add(effect, compatible, levels)

    async def _take_over_and_add(
        self,
        effect: LIFXEffect,
        compatible: list[Participant],
        asked: Mapping[ParticipantKey, float],
    ) -> None:
        """Add compatible participants to an effect, over what they run.

        Args:
            effect: The effect to add them to
            compatible: The compatible lights and light components
            asked: The levels the caller asked for, by participant key
        """
        # Newest wins, as in start(): a light running another effect leaves
        # that run with no restore in between. An effect that is not running
        # here takes no light from anywhere.
        inherited: dict[ParticipantKey, Inherited] = {}
        components: TakenComponents = {}
        if any(running.effect is effect for running in self._running.values()):
            inherited, components = await self._take_over(effect, compatible)

        async with self._lock:
            # Skip participants already running this effect
            new_participants: list[Participant] = []
            for participant in compatible:
                running = self._running.get(key_of(participant))
                if running and running.effect is effect:
                    continue
                new_participants.append(participant)

            if not new_participants:
                return

            # Find the task reference from existing participants
            task: asyncio.Task[None] | None = None
            for running in self._running.values():
                if running.effect is effect:
                    task = running.task
                    break

            if task is None:
                _LOGGER.warning(
                    {
                        "class": self.__class__.__name__,
                        "method": "add_lights",
                        "action": "no_task",
                        "values": {
                            "effect": type(effect).__name__,
                            "lights": len(new_participants),
                        },
                    }
                )
                return

            # Capture prestates in parallel for participants inheriting none
            to_capture = [p for p in new_participants if key_of(p) not in inherited]
            captured = await asyncio.gather(
                *(self._state_manager.capture_state(resolve(p)[0]) for p in to_capture)
            )
            prestates = {key: taken.prestate for key, taken in inherited.items()}
            prestates.update(zip([key_of(p) for p in to_capture], captured))
            inherit_components(prestates, components)
            levels = {key: _level_for(key, asked, inherited) for key in prestates}
            shown = {
                key: inherited[key].shown if key in inherited else ShownLevel()
                for key in prestates
            }

            # Create animators for frame-based effects
            if isinstance(effect, FrameEffect):
                await self._power_on_components(effect, new_participants)
                lend_levels(effect, levels, shown)
                await read_joining(
                    effect,
                    [
                        (light, name)
                        for participant in new_participants
                        for light, component in [resolve(participant)]
                        for name in ring_names(participant) or (component,)
                    ],
                )
                new_animators = await self._create_animators(effect, new_participants)
                add_writers(effect, new_animators)

            # Add to participants, a whole-light Mirror once for each ring
            effect.participants.extend(drawn_lights(effect, new_participants))

            # Register in running map
            for participant in new_participants:
                key = key_of(participant)
                self._running[key] = RunningEffect(
                    effect=effect,
                    prestate=prestates[key],
                    task=task,
                    level=levels[key],
                    restore_brightness=_owed(key, inherited),
                    shown=shown[key],
                )

            _LOGGER.debug(
                {
                    "class": self.__class__.__name__,
                    "method": "add_lights",
                    "action": "added",
                    "values": {
                        "effect": type(effect).__name__,
                        "added_count": len(new_participants),
                    },
                }
            )

    async def remove_lights(
        self, lights: Sequence[Participant], restore_state: bool = True
    ) -> None:
        """Remove participants from their running effect without stopping others.

        Closes animators, optionally restores state, and deregisters the
        lights or light components. A light also leaves the effects on its
        light components in this Conductor. If the last participant is
        removed, cancels the background task.

        Args:
            lights: Lights and light components to remove
            restore_state: Whether to restore pre-effect state (default True)

        Example:
            ```python
            # Remove a light and restore its state
            await conductor.remove_lights([light1])

            # Remove without restoring state
            await conductor.remove_lights([light2], restore_state=False)
            ```
        """
        await self._remove(self._members_of(lights), restore_state=restore_state)

    async def _remove(self, members: list[Member], *, restore_state: bool) -> None:
        """Remove each light or light component from its run; see remove_lights()."""
        tasks_to_cancel: set[asyncio.Task[None]] = set()
        to_restore: list[_Restore] = []

        async with self._lock:
            for light, component in members:
                key = participant_key(light, component)
                running = self._running.get(key)
                if not running:
                    continue

                effect = running.effect

                # Drop the participant and, for frame effects, its writers:
                # a whole-light Mirror draws through one for each ring
                matched = [
                    idx
                    for idx, member in enumerate(
                        drawn_members(effect, effect.participants)
                    )
                    if participant_key(*member) == key
                ]
                for idx in reversed(matched):
                    if isinstance(effect, FrameEffect):
                        drop_participant(effect, idx)
                    else:
                        del effect.participants[idx]
                if isinstance(effect, FrameEffect):
                    drop_level(effect, key)

                # Track for restoration
                if restore_state:
                    to_restore.append(
                        (
                            light,
                            component,
                            running.prestate,
                            running.restore_brightness,
                        )
                    )

                # Check if this was the last participant
                remaining = sum(
                    1
                    for r in self._running.values()
                    if r.task is running.task and r.effect is effect
                )
                # Count will include current light (not yet removed from _running)
                if remaining <= 1:
                    tasks_to_cancel.add(running.task)

                del self._running[key]

                _LOGGER.debug(
                    {
                        "class": self.__class__.__name__,
                        "method": "remove_lights",
                        "action": "removed",
                        "values": {
                            "serial": light.serial,
                            "component": component,
                            "effect": type(effect).__name__,
                            "restore_state": restore_state,
                        },
                    }
                )

        # Cancel orphaned tasks (outside lock)
        for task in tasks_to_cancel:
            if not task.done():
                task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)

        # Restore state (outside lock)
        if to_restore:
            await asyncio.gather(*(self._restore(*item) for item in to_restore))

    async def _take_prestate(self, light: Light) -> PreState:
        """Take a light out of every run, unrestored, and return its prior state.

        As ``start()`` does for a new effect: the light inherits the original
        prior state of the run it leaves, or has its state captured now, and
        takes over the original prior state of its light components' runs.

        Args:
            light: The light leaving its runs

        Returns:
            The state stopping whatever the light runs next restores, at the
            brightness last set on it during the runs it leaves
        """
        inherited, components = await self._take_over(None, [light])
        prestates = {
            key: prestate_at(light, None, taken.prestate, taken.restore_brightness)
            for key, taken in inherited.items()
        }
        if light.serial not in prestates:
            prestates[light.serial] = await self._state_manager.capture_state(light)
        inherit_components(prestates, components)
        return prestates[light.serial]

    async def _restore(
        self,
        light: Light,
        component: ComponentName | None,
        prestate: PreState,
        brightness: float | None = None,
    ) -> None:
        """Restore a whole light, or one light component of it.

        Args:
            light: The light to restore
            component: The light component to restore, or None for the light
            prestate: The state from before any effect
            brightness: The level last set during the run, if any. The state
                is scaled before the state manager sees it, so its settle
                window remembers what the light really got back.
        """
        prestate = prestate_at(light, component, prestate, brightness)
        if component is None:
            await self._state_manager.restore_state(light, prestate)
        else:
            await self._state_manager.restore_component(
                cast("ComponentMatrixLight", light), component, prestate
            )

    async def _run_effect_with_cleanup(
        self, effect: LIFXEffect, participants: list[Light]
    ) -> None:
        """Run effect and handle cleanup on completion or error.

        Args:
            effect: The effect to run
            participants: List of lights participating in the effect
        """
        try:
            # Run the effect
            await effect.async_perform(participants)

            # Close animators for frame effects, once each writer has said
            # which light component its light draws on
            members = drawn_members(effect, participants)
            if isinstance(effect, FrameEffect):
                effect.close_animators()

            # Effect completed successfully - restore state
            _LOGGER.debug(
                {
                    "class": self.__class__.__name__,
                    "method": "_run_effect_with_cleanup",
                    "action": "complete",
                    "values": {
                        "effect": type(effect).__name__,
                        "participant_count": len(participants),
                    },
                }
            )
            async with self._lock:
                # Only restore state if the effect wants it
                if effect.restore_on_complete:
                    # A whole-light Mirror appears once for each ring, and is
                    # restored once.
                    to_restore: dict[ParticipantKey, _Restore] = {}
                    for light, component in members:
                        key = participant_key(light, component)
                        running = self._running.get(key)
                        if running:
                            to_restore[key] = (
                                light,
                                component,
                                running.prestate,
                                running.restore_brightness,
                            )

                    # Restore all participants in parallel
                    if to_restore:
                        await asyncio.gather(
                            *(self._restore(*item) for item in to_restore.values())
                        )

                # Remove from running registry
                for member in members:
                    self._running.pop(participant_key(*member), None)

        except asyncio.CancelledError:
            # Effect was cancelled via stop() - this is expected
            _LOGGER.debug(
                {
                    "class": self.__class__.__name__,
                    "method": "_run_effect_with_cleanup",
                    "action": "cancel",
                    "values": {
                        "effect": type(effect).__name__,
                        "participant_count": len(participants),
                    },
                }
            )
            raise  # Re-raise so task.cancel() completes
        except Exception as e:
            # Unexpected error during effect execution
            _LOGGER.error(
                {
                    "class": self.__class__.__name__,
                    "method": "_run_effect_with_cleanup",
                    "action": "error",
                    "error": str(e),
                    "values": {
                        "effect": type(effect).__name__,
                        "participant_count": len(participants),
                    },
                },
                exc_info=True,
            )
            # Close animators for frame effects
            members = drawn_members(effect, participants)
            if isinstance(effect, FrameEffect):
                effect.close_animators()

            # Clean up by removing from running registry
            async with self._lock:
                for member in members:
                    self._running.pop(participant_key(*member), None)

    async def _filter_compatible_lights(
        self, effect: LIFXEffect, participants: Sequence[Participant]
    ) -> list[Participant]:
        """Filter lights and light components based on effect requirements.

        Delegates compatibility checking to the effect's is_light_compatible()
        method, allowing effects to define their own requirements. A light
        component is checked through its light. It takes part only in effects
        that draw frames: suitability for its shape is advice, so an effect is
        refused only when it cannot draw on a light component at all.

        Args:
            effect: The effect to filter for
            participants: All lights and light components

        Returns:
            The participants compatible with the effect
        """

        # Check all participants in parallel using the effect's own check
        async def check_compatibility(
            participant: Participant,
        ) -> tuple[Participant, bool]:
            """Check if a single participant is compatible with the effect."""
            light, component = resolve(participant)
            if component is not None and not isinstance(effect, FrameEffect):
                is_compatible = False
            elif _streams_to_serialized(effect, light):
                _LOGGER.warning(
                    {
                        "class": "Conductor",
                        "method": "_filter_compatible_lights",
                        "action": "skip_serialized",
                        "values": {
                            "serial": light.serial,
                            "effect": type(effect).__name__,
                            "reason": (
                                "host firmware 1.x takes one request at a time; "
                                "streamed frames would reboot it"
                            ),
                        },
                    }
                )
                return (participant, False)
            else:
                is_compatible = await effect.is_light_compatible(light)

            if not is_compatible:
                _LOGGER.debug(
                    {
                        "class": "Conductor",
                        "method": "_filter_compatible_lights",
                        "action": "filter",
                        "values": {
                            "serial": light.serial,
                            "component": component,
                            "effect": type(effect).__name__,
                            "compatible": False,
                        },
                    }
                )

            return (participant, is_compatible)

        results = await asyncio.gather(
            *(check_compatibility(participant) for participant in participants)
        )

        # Filter to only compatible participants
        return [participant for participant, is_compatible in results if is_compatible]

    async def _power_on_components(
        self, effect: LIFXEffect, participants: Sequence[Participant]
    ) -> None:
        """Turn on only the light components an effect starts on, where off.

        This happens before the light component draws, so its frames start on
        a light whose other light component is already dark. A light that is
        on is left as it is, and so is every whole-light participant: the
        effect powers those on itself.

        Args:
            effect: The effect about to start
            participants: The lights and light components it starts on
        """
        if not effect.power_on:
            return
        for participant in participants:
            if isinstance(participant, LightComponent):
                await power_on_component(
                    participant.light, participant.name, POWER_ON_TRANSITION_DURATION
                )

    async def _create_animators(
        self, effect: FrameEffect, participants: Sequence[Participant]
    ) -> list[AnimatorWriter]:
        """Borrow each participant's own Animator for this effect run.

        Every light owns one Animator (``light.animator``), shared with
        direct frame senders such as LedFx, so the effect's frames and theirs
        go through one writer and one ack gate. The effect draws through a
        writer with its own canvas and transition duration. A light
        component's writer draws on its slot of its light's Animator.

        Args:
            effect: The frame effect (used to determine duration_ms from fps)
            participants: Lights and light components to borrow Animators for

        Returns:
            List of writers, one per participant, and one per ring of a
            whole-light Mirror
        """
        # Use 1.5x frame interval for duration so transitions overlap.
        # This prevents micro-gaps from asyncio scheduling jitter.
        duration_ms = int(1500 / effect.fps)
        writers: list[AnimatorWriter] = []

        try:
            for participant in participants:
                if isinstance(participant, LightComponent):
                    writers.append(
                        await component_writer(
                            participant.light, participant.name, duration_ms
                        )
                    )
                    continue
                rings = ring_names(participant)
                if rings:
                    # A whole-light Mirror effect draws each ring through a writer
                    light = cast("ComponentMatrixLight", participant)
                    for ring in rings:
                        writers.append(
                            await component_writer(
                                light, ring, duration_ms, whole_light=True
                            )
                        )
                    continue
                # start() and add_lights() already applied the Thread guard, and
                # left serialized lights out of effects that stream frames.
                animator = await participant.animator._prepare_geometry()
                writers.append(animator._writer(duration_ms=duration_ms))
        except BaseException:
            # The run never starts, so a light component's writer left open
            # would hold its cells for good.
            for writer in writers:
                writer.close()
            raise

        return writers

    def __repr__(self) -> str:
        """String representation of Conductor."""
        return f"Conductor(running_effects={len(self._running)})"


def _levels_by_key(
    effect: LIFXEffect,
    participants: Sequence[Participant],
    brightness: float | Sequence[float] | None,
) -> dict[ParticipantKey, float]:
    """Check the levels a caller asked for and match them to participants.

    Done before any participant is left out as incompatible, so each level
    goes to the participant it was given for.

    Returns:
        The level of each participant, or nothing if none were asked for

    Raises:
        ValueError: If a level is out of range, there is not one for each
            participant, or the effect draws no frames
    """
    if brightness is None:
        return {}
    if not isinstance(effect, FrameEffect):
        raise ValueError(
            f"{type(effect).__name__} draws no frames, so it takes no brightness"
        )
    if isinstance(brightness, Sequence):
        levels = list(brightness)
        if len(levels) != len(participants):
            raise ValueError(
                f"brightness must be one level, or one for each of the "
                f"{len(participants)} participants, got {len(levels)}"
            )
    else:
        levels = [brightness] * len(participants)
    for level in levels:
        check_level(level)
    return {key_of(p): float(level) for p, level in zip(participants, levels)}


def _level_for(
    key: ParticipantKey,
    asked: Mapping[ParticipantKey, float],
    inherited: Mapping[ParticipantKey, Inherited],
) -> Level:
    """The level a participant starts at: asked for, kept, or full."""
    if key in asked:
        return Level(asked[key])
    return inherited[key].level if key in inherited else Level()


def _owed(
    key: ParticipantKey, inherited: Mapping[ParticipantKey, Inherited]
) -> float | None:
    """The brightness an earlier run already owes a participant's restore."""
    return inherited[key].restore_brightness if key in inherited else None


def _streams_to_serialized(effect: LIFXEffect, light: Light) -> bool:
    """Whether an effect would stream frames to a serialized light.

    A light on host firmware major version 1 reboots when packets reach it
    while it is still answering the previous one (ADR 0003). Its requests
    go one at a time through a shared queue, and frames go out over the
    Animator's own socket, outside it. A frame-streaming effect therefore
    leaves such a light out, with a WARNING, rather than streaming to it or
    sending its frames through the queue, where they would hold up every
    other request to the light. An effect that writes each light only now
    and then (EffectColorloop) goes through the queue and still runs.
    """
    return (
        isinstance(effect, FrameEffect)
        and effect._streams_frames
        and light.serialized is True
    )


def _refuse_thread_frames(
    effect: LIFXEffect,
    participants: Sequence[Participant],
    caller: str,
    *,
    enable_thread: bool,
) -> None:
    """Refuse a frame-drawing effect if any participant's light is Thread.

    Checked before anything is captured or changed, so a refusal leaves
    every participant as it was. See ``Conductor.start()``.

    Raises:
        LifxUnsupportedCommandError: If the effect draws frames, a
            participant's light is evidenced as Thread and
            ``enable_thread`` is False
    """
    if not isinstance(effect, FrameEffect) or not effect._streams_frames:
        return
    for participant in participants:
        resolve(participant)[0]._refuse_thread_frames(
            caller, enable_thread=enable_thread
        )


class _LightEffects:
    """The effect runner lights use for their own start and stop calls.

    Each light keeps one Conductor for runs started on it, or on one of its
    light components, directly.
    """

    def __init__(self) -> None:
        self._conductors: weakref.WeakKeyDictionary[Light, Conductor] = (
            weakref.WeakKeyDictionary()
        )

    def conductor_for(self, light: Light) -> Conductor:
        """The Conductor a light keeps for runs started on it directly."""
        conductor = self._conductors.get(light)
        if conductor is None:
            conductor = Conductor()
            self._conductors[light] = conductor
        return conductor

    async def start(
        self,
        participant: Participant,
        effect: object,
        *,
        enable_thread: bool = False,
        prestate: PriorState | None = None,
    ) -> None:
        """Start a software effect on one light or light component alone.

        ``prestate`` is used only when the participant inherits none.

        Raises:
            TypeError: If ``effect`` is not a software effect, or a light
                component's effect does not draw frames
        """
        if isinstance(participant, LightComponent):
            if not isinstance(effect, FrameEffect):
                raise TypeError(
                    "A light component runs software effects that draw frames, "
                    f"not {type(effect).__name__}"
                )
        elif not isinstance(effect, LIFXEffect):
            raise TypeError(
                f"start_effect() takes a software effect, got {type(effect).__name__}"
            )
        # Refuse here so the message names the method the caller used.
        _refuse_thread_frames(
            effect, [participant], "start_effect()", enable_thread=enable_thread
        )
        supplied = (
            {key_of(participant): cast("PreState", prestate)}
            if prestate is not None
            else {}
        )
        await self.conductor_for(resolve(participant)[0])._start(
            effect, [participant], enable_thread=enable_thread, supplied=supplied
        )

    async def leave_every_run(
        self, participant: Participant, *, restore_state: bool = True
    ) -> None:
        """Remove a light or light component from every run it is part of."""
        await Conductor._leave_every_run(participant, restore_state=restore_state)

    async def take_prestate(self, light: Light) -> PriorState:
        """Take a light out of every run, unrestored, and return its prior state."""
        return await self.conductor_for(light)._take_prestate(light)

    async def restore_prestate(self, light: Light, prestate: PriorState) -> None:
        """Put back a prior state ``take_prestate()`` returned."""
        await self.conductor_for(light)._restore(
            light, None, cast("PreState", prestate)
        )

    def runs_any(self, participant: Participant) -> bool:
        """Whether a software effect runs on a light or light component."""
        return Conductor._runs_any(participant)

    def runs_whole_light(self, light: Light) -> bool:
        """Whether a whole-light software effect runs on a light."""
        return Conductor._runs_whole_light(light)

    def runs_mood_effect(self, light: Light) -> bool:
        """Whether a mood software effect runs on a whole light."""
        return self.mood_run(light) is not None

    def mood_run(self, light: Light) -> LIFXEffect | None:
        """The mood software effect running on a whole light, if any."""
        effect = Conductor._whole_light_effect(light)
        if isinstance(effect, EffectScroll) or (
            isinstance(effect, EffectColorloop) and effect.palette is not None
        ):
            return effect
        return None

    def scroll_effect(self, frame: list[list[HSBK]], vertical: bool) -> LIFXEffect:
        """The effect that scrolls a painted matrix mood."""
        return EffectScroll(frame=frame, vertical=vertical)

    def palette_effect(self, colors: list[HSBK]) -> LIFXEffect:
        """Step through a mood's colours at the app's pace."""
        return EffectColorloop(
            palette=colors,
            period=MOOD_BULB_STEP_SECONDS * len(colors),
            transition=MOOD_BULB_FADE_SECONDS,
        )

    async def start_together(
        self,
        lights: Sequence[Light],
        effect: LIFXEffect,
        *,
        prestates: Sequence[PriorState],
    ) -> None:
        """Start one software effect on the first light's Conductor."""
        if not lights:
            return
        supplied = {
            key_of(light): cast("PreState", prestate)
            for light, prestate in zip(lights, prestates, strict=True)
        }
        await self.conductor_for(lights[0])._start(
            effect, list(lights), enable_thread=False, supplied=supplied
        )


_LIGHT_EFFECTS = _LightEffects()
register_effect_runner(_LIGHT_EFFECTS)


def own_conductor(light: Light) -> Conductor:
    """The Conductor a light keeps for runs started on it, or its light components.

    ``light.start_effect()`` and a light component's ``start_effect()`` run
    their effect on this Conductor.
    """
    return _LIGHT_EFFECTS.conductor_for(light)
