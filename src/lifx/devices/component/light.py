"""Shared transition and observation rules for Ceiling and Mirror lights.

Both light components share one tile and one hardware transition. Keep the last
written target while the firmware reports intermediate colours, and serialise
read/compose/write operations so concurrent callers cannot lose each other's
changes. Received colours remain observations, separate from pending targets and
colours remembered for the next turn-on.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lifx.animation.animator import AnimatorWriter
from lifx.animation.framebuffer import FrameBuffer
from lifx.animation.slots import ComponentSlot
from lifx.color import HSBK
from lifx.const import DEFAULT_MAX_RETRIES, DEFAULT_REQUEST_TIMEOUT, LIFX_UDP_PORT
from lifx.devices.component.participant import ComponentName, LightComponent
from lifx.devices.component.state import Pending, hsk_matches, is_dark
from lifx.devices.effect_runner import effect_runner
from lifx.devices.light import wait_until_off
from lifx.devices.matrix import MatrixLight, TileInfo
from lifx.exceptions import LifxError

if TYPE_CHECKING:
    from lifx.theme import Theme

_POWER_ON = 65535


@dataclass(frozen=True)
class _ComponentFields:
    """Map one light component to its existing named state fields."""

    name: ComponentName
    colours: str
    scalar: bool = False

    def read(self, state: Any, prefix: str = "") -> list[HSBK] | None:
        """Read scalar and list fields through the same internal representation."""
        value = getattr(state, prefix + self.colours)
        if value is None:
            return None
        return [value] if self.scalar else list(value)

    def write(self, state: Any, colours: list[HSBK], prefix: str = "") -> None:
        """Preserve the public scalar/list representation, copying lists."""
        setattr(
            state, prefix + self.colours, colours[0] if self.scalar else list(colours)
        )


class ComponentMatrixLight(MatrixLight):
    """Matrix light whose two light components share one transition.

    Device adapters supply positions and state-field mappings. This module owns
    the operation sequence, including pending targets and partial-success state.
    """

    _component_fields: tuple[_ComponentFields, _ComponentFields]
    _state_file: str | None

    def __init__(
        self,
        serial: str,
        ip: str,
        port: int = LIFX_UDP_PORT,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_retries: int | None = DEFAULT_MAX_RETRIES,
        *,
        fetch_wifi_info: bool = False,
        fetch_thread_info: bool = False,
        fetch_radio_info: bool = False,
        fetch_ambient_light: bool = False,
        serialized: bool | None = None,
    ) -> None:
        """Initialise shared state; see Device for connection parameters."""
        super().__init__(
            serial,
            ip,
            port,
            timeout,
            max_retries,
            fetch_wifi_info=fetch_wifi_info,
            fetch_thread_info=fetch_thread_info,
            fetch_radio_info=fetch_radio_info,
            fetch_ambient_light=fetch_ambient_light,
            serialized=serialized,
        )
        self._pending_tile: Pending[list[HSBK]] = Pending()
        self._pending_power: Pending[int] = Pending()
        self._component_lock = asyncio.Lock()
        self._component_lock_loop: asyncio.AbstractEventLoop | None = None
        self._component_owner: asyncio.Task[Any] | None = None
        self._writing_tile = False
        self._writing_power = False
        # Baseline for detecting changes, not a substitute for a hardware read.
        # During our own fade this holds the target, not intermediate reports.
        self._known_tile: dict[int, HSBK] = {}
        # A Ceiling 13x26 downlight spans two responses. Only decide whether an
        # entire component is dark after observing all of its zones.
        self._observed_positions: set[int] = set()
        self._changed_positions: set[int] = set()
        self._light_components: dict[str, LightComponent] = {}
        # Light components whose stored colours were deliberately reset to
        # None, so the next save removes them from the state file too.
        self._unset_stored: set[str] = set()
        # How many times each light component was given colors by name, so a
        # restore of older ones can tell that newer ones were chosen since.
        self._color_choices: Counter[str] = Counter()
        # Light components darkened for an effect on a light that was off, by
        # the turn-on of the other light component or by a restore while the
        # light stayed on for the other: the dark colours left on the tile,
        # and the colours from before the effect. Forgotten when the light is
        # next powered on, or its caller changes the light component.
        self._left_dark: dict[str, tuple[list[HSBK | None], list[HSBK]]] = {}
        # Whether this object has powered the light off since it last powered
        # it on: an effect can power on a light that is already coming on.
        self._powered_off = False

    def _component_positions(self, component: str) -> tuple[int, ...]:
        """Return buffer positions in the device's public colour order."""
        raise NotImplementedError

    def _component_canvas(
        self, component: str, light_canvas: FrameBuffer
    ) -> tuple[FrameBuffer, tuple[int, ...]]:
        """Return the canvas an effect on a light component draws on.

        A light component with one zone, such as a Ceiling uplight, draws on
        a single pixel. Any other draws on the whole light's canvas, and only
        its own cells reach the tile: a Ceiling downlight's frames drop the
        uplight cell.

        Args:
            component: The light component's name
            light_canvas: The whole light's canvas on its Animator

        Returns:
            The canvas, and for each of the light component's buffer positions
            the index of the mapped frame that colours it
        """
        positions = self._component_positions(component)
        if len(positions) == 1:
            return FrameBuffer(pixel_count=1, canvas_width=1, canvas_height=1), (0,)
        return light_canvas, positions

    def _component_wraps(self, _component: str) -> bool:
        """Whether a light component's canvas is a ring that wraps."""
        return False

    def _light_component(self, component: str) -> LightComponent:
        """Return the effect participant for a light component, made once."""
        participant = self._light_components.get(component)
        if participant is None:
            participant = LightComponent(self, self._fields(component).name)
            self._light_components[component] = participant
        return participant

    def _animating_components(self) -> frozenset[str]:
        """Names of the light components a software effect is drawing on."""
        if self._animator is None:
            return frozenset()
        return self._animator._animating()

    async def _stop_component_effect(self, component: str) -> bool:
        """Stop the software effect drawing on a light component, if any.

        A caller's colour or power change to the animating light component
        wins over its effect, as a newer effect would: the effect stops with
        no restore in between, and any other participants of its run carry
        on.

        Returns:
            True if an effect was drawing on the light component
        """
        runner = effect_runner()
        if component not in self._animating_components() and (
            not runner.runs_whole_light(self)
        ):
            return False
        # A whole-light effect moves onto the other light component.
        await runner.leave_every_run(
            self._light_component(component), restore_state=False
        )
        return True

    async def _component_writer(
        self,
        component: str,
        duration_ms: int,
        *,
        whole_light: bool = False,
        canvas: FrameBuffer | None = None,
    ) -> AnimatorWriter:
        """Borrow the light's Animator to draw on one light component's slot.

        The first slot holds the tile the light shows now, so the other light
        component keeps its colours while the effect runs.

        Args:
            component: The light component's name
            duration_ms: Transition duration for the writer's frames
            whole_light: True if the writer draws this light component's
                share of a whole-light effect
            canvas: The whole light's canvas, for a whole-light effect that
                moved onto this light component and keeps drawing the canvas
                it started with; each of the light component's cells then
                takes its own cell of the frame. None draws on the light
                component's own shape.

        Returns:
            A writer whose frames land on the light component's slot
        """
        async with self._component_operation():
            tile = await self._tile_colors_for_update()
        if whole_light:
            # A whole-light effect owns the whole tile: positions that belong
            # to no light component, such as a Mirror's chipless ones, stay
            # dark while it runs.
            owned = {
                position
                for fields in self._component_fields
                for position in self._component_positions(fields.name)
            }
            tile = [
                colour if position in owned else self._unlit(colour)
                for position, colour in enumerate(tile)
            ]
        # Only an effect run reaches here, after the Conductor's Thread guard.
        animator = await self.animator.prepare(enable_thread=True)
        positions = self._component_positions(component)
        canvas, sources = (
            self._component_canvas(component, animator._require_geometry().framebuffer)
            if canvas is None
            else (canvas, positions)
        )
        slot = ComponentSlot(component, positions, sources)
        return animator._slot_writer(
            slot,
            canvas,
            tile,
            duration_ms=duration_ms,
            wraps=self._component_wraps(component),
            whole_light=whole_light,
        )

    async def _restore_component(
        self,
        component: str,
        before: list[HSBK] | None,
        was_on: bool,
        snapshot: dict[str, list[HSBK] | None] | None,
    ) -> None:
        """Return one light component to its state before a software effect.

        A light component that was lit gets its colours back. One that was
        dark, or whose light was off, is turned off again, which powers the
        light off when the other light component is dark and has no effect;
        the light component's earlier colours then go back on the tile while
        the light is off, so no effect frame shows at the next power-on. So
        do the other light component's, when it still holds the darkened
        colours the effect's turn-on left, so the next whole-light power-on
        shows the picture from before the effect.
        While the other light component animates, the write goes to its held
        tile. Either way the light component's stored colours are those from
        before the effect, none if it had none, and the other light
        component is left as it is, stored colours included.

        Args:
            component: The light component's name
            before: The whole tile, in buffer order, captured before the
                effect, or None if it could not be read
            was_on: Whether the light was on before the effect
            snapshot: Both light components' stored colours before the
                effect, or None if they were not known
        """
        colours = (
            [before[p] for p in self._component_positions(component)]
            if before is not None
            else None
        )
        if before is not None:
            # An effect that started after another one turned the light on
            # captured this light component already darkened.
            before = self._undarkened(before)
        if was_on and colours is not None and not is_dark(colours):
            await self._set_component_colors(component, colours, 0.0)
        elif not was_on or colours is not None:
            await self._turn_component_off(component, None, 0.0)
            if before is not None:
                await self._rewrite_while_off(component, before)
        if snapshot is not None:
            stored = snapshot[component]
            async with self._component_operation():
                if stored is None:
                    self._unset_stored_colors(component)
                else:
                    self._set_stored_colors(component, stored)
            await self._persist_component_state()

    async def _rewrite_while_off(self, component: str, before: list[HSBK]) -> None:
        """Put the earlier picture back on a light that is off.

        Turning a light component off can power the light off with the
        effect's last frame still on the tile, which a later power-on would
        show. Writing its earlier colours back while the light is off shows
        nothing and leaves stored colours alone. If the light does not report
        off, or its power cannot be read, nothing is written: a write to a
        light that may still be lit would flash.

        Turning on only the light component for its effect darkened the other
        one, and a restore darkens a light component while the light has to
        stay on for the other. While the other light component still holds
        exactly the colours that left, and draws no effect, its earlier
        colours go back too, so a whole-light power-on shows both light
        components as they were. One whose caller changed it since keeps that
        change (`_left_dark`).

        Args:
            component: The light component the effect drew on
            before: The whole tile, in buffer order, captured before the effect
        """
        async with self._component_operation():
            positions = self._component_positions(component)
            if await self._power_for_update() != 0:
                # The other light component keeps the light on: the restore
                # that powers it off later puts these colours back.
                self._left_dark[component] = (
                    [self._known_tile.get(p) for p in positions],
                    [before[p] for p in positions],
                )
                return
            # The light acknowledges the power-off before it goes dark; a
            # write in that window flashes the earlier picture, so nothing is
            # written until the light reports off.
            try:
                off = await wait_until_off(self)
            except LifxError:
                off = False
            if not off:
                return
            tile = await self._tile_colors_for_update()
            for position in positions:
                tile[position] = before[position]
            tile = self._undarkened(tile, leave=self._animating_components())
            await self._write_tile(tile, 0.0)

    def _undarkened(
        self, tile: list[HSBK], *, leave: Collection[str] = ()
    ) -> list[HSBK]:
        """Undo in a tile the darkening done for effects.

        Args:
            tile: The whole tile, in buffer order
            leave: Light components to leave as they are

        Returns:
            A copy in which each light component that shows exactly the dark
            colours an effect left has its colours from before that effect
        """
        tile = list(tile)
        for component, (dark, earlier) in self._left_dark.items():
            positions = self._component_positions(component)
            if component not in leave and [tile[p] for p in positions] == dark:
                for position, colour in zip(positions, earlier):
                    tile[position] = colour
        return tile

    async def _power_on_component(self, component: str, duration: float) -> None:
        """Turn on only one light component of a light that is off.

        The light component gets its stored colours or a brightness inferred
        from the other light component, the other light component is darkened
        and the light powers on. A light that is already on is left as it is.

        Args:
            component: The light component's name
            duration: Power-on transition in seconds
        """
        async with self._component_operation():
            if await self._power_for_update() == 0:
                other = self._other_component(component)
                colours = await self._light_component_from_off(
                    component, None, duration
                )
                # An effect that starts on the other one next finds it dark,
                # so remember what the light showed when it was off.
                self._left_dark = {other: ([self._unlit(c) for c in colours], colours)}
        await self._persist_component_state()

    async def _save_state_to_file(self) -> None:
        """Persist through the device's existing schema and error policy."""
        raise NotImplementedError

    def _fields(self, component: str) -> _ComponentFields:
        """Find the state mapping for a light component."""
        for fields in self._component_fields:
            if fields.name == component:
                return fields
        raise ValueError(f"Unknown light component: {component}")

    def _other_component(self, component: str) -> ComponentName:
        """Return the other side of this light."""
        first, second = self._component_fields
        return second.name if component == first.name else first.name

    def _has_component_state(self) -> bool:
        """Initialisation can temporarily hold only a parent state object."""
        return self._state is not None and hasattr(
            self._state, self._component_fields[0].colours
        )

    @asynccontextmanager
    async def _component_operation(self) -> AsyncIterator[None]:
        """Own one state-changing operation, including its nested write paths.

        Ownership is task-local, not inherited by child tasks. In particular the
        uniform-tile SetColor shortcut must not reacquire our non-reentrant lock.
        This lock is specific to the shared state of this device instance; raw
        matrix commands and Animator keep their existing packet behaviour.
        """
        task = asyncio.current_task()
        if task is not None and task is self._component_owner:
            yield
            return
        # An asyncio.Lock binds to the loop that first waits on it. A light
        # outlives one asyncio.run(), and nothing from an earlier loop can
        # still hold the lock, so each new loop gets a fresh one.
        loop = asyncio.get_running_loop()
        if self._component_lock_loop is not loop:
            self._component_lock = asyncio.Lock()
            self._component_lock_loop = loop
        async with self._component_lock:
            self._component_owner = task
            try:
                yield
            finally:
                self._component_owner = None

    async def _persist_component_state(self) -> None:
        """Use existing best-effort persistence after state handling completes."""
        if self._state_file:
            await self._save_state_to_file()

    def _zones_changed(self) -> None:
        """Forget pending colours after raw writes, effects or Animator startup."""
        super()._zones_changed()
        if self._animator is not None:
            self._animator._forget_hold()
        self._pending_tile.clear()
        self._known_tile.clear()
        self._observed_positions.clear()
        self._changed_positions.clear()

    def _stored_colors(self, component: str) -> list[HSBK] | None:
        """Return remembered colours only when they fit this component."""
        colours = self._fields(component).read(self.state, "stored_")
        if colours is None or len(colours) != len(self._component_positions(component)):
            return None
        return colours

    def _set_stored_colors(self, component: str, colors: list[HSBK]) -> None:
        """Remember restoration colours in the existing named fields."""
        self._fields(component).write(self.state, colors, "stored_")

    def _unset_stored_colors(self, component: str) -> None:
        """Forget a light component's stored colours, in memory and on save."""
        setattr(self.state, "stored_" + self._fields(component).colours, None)
        self._unset_stored.add(component)

    def _unset_state_entries(self) -> dict[str, None]:
        """State-file entries to remove: stored colours reset and still unset.

        A stored colour that is merely absent, such as one that failed to
        load, leaves its saved entry alone; only a deliberate reset removes
        it.
        """
        return {
            name: None
            for name in sorted(self._unset_stored)
            if self._fields(name).read(self.state, "stored_") is None
        }

    def _saved_state_entries(self, entries: dict[str, Any]) -> None:
        """Note that a save wrote these entries, so resets are not resent."""
        self._unset_stored.difference_update(entries)

    def _stored_colors_snapshot(self) -> dict[str, list[HSBK] | None] | None:
        """Copy both components' stored colours, or None before state exists."""
        if not self._has_component_state():
            return None
        return {
            fields.name: fields.read(self.state, "stored_")
            for fields in self._component_fields
        }

    async def _reinstate_stored_colors(
        self,
        snapshot: dict[str, list[HSBK] | None],
        choices: Mapping[str, int] | None = None,
    ) -> None:
        """Put back stored colours copied before a whole-light software effect.

        Restoring the tile and power after an effect goes through paths that
        remember colours (uniform-tile SetColor, power-off capture), and tile
        reads while frames play adopt frame colours. None of those are colours
        the user chose, so the copy taken before the effect wins.

        Args:
            snapshot: Both light components' stored colours
            choices: The colour choices counted when the snapshot was taken.
                A light component with a newer one keeps it. None puts both
                light components back whatever was chosen since.
        """
        async with self._component_operation():
            for fields in self._component_fields:
                name = fields.name
                if choices is not None and self._color_choices[name] != choices[name]:
                    continue
                colours = snapshot[fields.name]
                if colours is None:
                    self._unset_stored_colors(fields.name)
                else:
                    fields.write(self.state, colours, "stored_")
        await self._persist_component_state()

    def _set_component_state(
        self, component: str, colors: list[HSBK], *, stored: bool = False
    ) -> None:
        """Publish colours and last-known colours, optionally remembering them."""
        fields = self._fields(component)
        fields.write(self.state, colors)
        fields.write(self.state, colors, "last_")
        if stored:
            fields.write(self.state, colors, "stored_")

    def _update_component_flags(self) -> None:
        """Derive on/off flags from known power and the last-known colours."""
        if not self._has_component_state():
            return
        for fields in self._component_fields:
            colours = fields.read(self.state, "last_")
            if colours is not None:
                setattr(
                    self.state,
                    f"{fields.name}_is_on",
                    bool(self.state.power > 0 and not is_dark(colours)),
                )

    def _publish_tile(self, tile: list[HSBK]) -> None:
        """Publish a complete known tile without changing restoration colours."""
        if not self._has_component_state():
            return
        self._state.tile_colors = list(tile)
        for fields in self._component_fields:
            colours = [tile[p] for p in self._component_positions(fields.name)]
            self._set_component_state(fields.name, colours)
        self._update_component_flags()

    async def _tile_colors_for_update(self) -> list[HSBK]:
        """Compose from the held tile, our pending target, or a fresh read.

        While a software effect draws on a light component, the other light
        component lives in the Animator's held tile, and so do its changes.
        """
        held = self._animator._held_tile() if self._animator is not None else None
        if held is not None:
            return held
        pending = self._pending_tile.get()
        if pending is not None:
            return pending
        tile = (await self.get_all_tile_colors())[0]
        if any(
            position >= len(tile)
            for fields in self._component_fields
            for position in self._component_positions(fields.name)
        ):
            raise LifxError(
                f"Device returned {len(tile)} zones, too few for the component layout"
            )
        return tile

    async def _write_tile(self, tile_colors: list[HSBK], duration: float) -> None:
        """Write and publish a complete tile only after the write succeeds.

        While a software effect draws on a light component, the tile goes to
        the Animator's held tile instead: the effect's next frame carries it.
        """
        if self._animator is not None and self._animator._animating():
            # The write never reaches set_matrix_colors, which ends a tracked
            # theme or mood for every other tile write.
            self._clear_paint_record()
            self._animator._retarget_hold(tile_colors, duration)
            self._known_tile = dict(enumerate(tile_colors))
            self._publish_tile(tile_colors)
            return
        # The side being written was checked on the way in; the other side was
        # read back from the device, so it is clamped rather than refused.
        tile_colors = self._clamp_colors(tile_colors)
        self._writing_tile = True
        self._observed_positions.clear()
        self._changed_positions.clear()
        try:
            await self.set_matrix_colors(0, tile_colors, duration=int(duration * 1000))
        except BaseException:
            # A failed/cancelled request may have reached the hardware. Do not
            # continue composing from an earlier target as though it had not.
            self._pending_tile.clear()
            raise
        finally:
            self._writing_tile = False
        self._pending_tile.record(tile_colors, duration)
        self._known_tile = dict(enumerate(tile_colors))
        self._publish_tile(tile_colors)

    async def _power_for_update(self) -> int:
        """Trust recent power writes while GetPower still reports old power."""
        pending = self._pending_power.get()
        power = pending if pending is not None else await self.get_power()
        if self._state is not None:
            self._state.power = power
        return power

    async def refresh_state(self) -> None:
        """Refresh state from hardware, including both light components.

        Fetches color, tiles, tile colors and effect, then derives each light
        component's colours and on/off flag from them. GetPower and Get64 lag
        an acknowledged write (see `Pending`), so while this light's own power
        or tile write is still pending, its value is published instead of
        the device's report. Otherwise a refresh straight after a component
        write that powered the light on or off would show the component back
        in its old state.

        Raises:
            LifxTimeoutError: If device does not respond
            LifxDeviceNotFoundError: If device cannot be reached
        """
        await super().refresh_state()
        power = self._pending_power.get()
        if power is not None:
            self._state.power = power
        tile = self._pending_tile.get()
        self._publish_tile(self._state.tile_colors if tile is None else tile)

    def _record_power(self, on: bool, duration: float) -> None:
        """Record successful power and update both sides even after partial work."""
        self._pending_power.record(
            _POWER_ON if on else 0, duration, trust_for_duration=not on
        )
        self._observed_positions.clear()
        self._changed_positions.clear()
        if on and self._powered_off:
            self._left_dark.clear()
        self._powered_off = not on
        if self._state is not None:
            self._state.power = _POWER_ON if on else 0
            self._update_component_flags()

    async def _write_power(self, on: bool | int, duration: float) -> None:
        """Send power without re-entering whole-light colour capture."""
        # Retain the last completed power write on failure: firmware may
        # still report the old power level during a pending power-off fade.
        self._writing_power = True
        try:
            await super().set_power(on, duration)
        finally:
            self._writing_power = False
        self._record_power(bool(on), duration)

    def _normalise_colors(
        self,
        component: str,
        colors: HSBK | list[HSBK],
        *,
        zero_message: str,
    ) -> list[HSBK]:
        """Validate and expand one side's colours before doing any I/O."""
        count = len(self._component_positions(component))
        if isinstance(colors, HSBK):
            if is_dark([colors]):
                raise ValueError(zero_message)
            self._check_colors(colors)
            return [colors] * count
        if is_dark(colors):
            raise ValueError(zero_message)
        if len(colors) != count:
            raise ValueError(
                f"Expected {count} colors for {component}, got {len(colors)}"
            )
        self._check_colors(*colors)
        return list(colors)

    async def _set_component_colors(
        self, component: str, colors: HSBK | list[HSBK], duration: float
    ) -> None:
        """Set one side, preserving the other side's colours or fade target."""
        targets = self._normalise_colors(
            component,
            colors,
            zero_message=(
                f"Cannot set {component} colors with brightness=0. "
                f"Use turn_{component}_off() instead."
            ),
        )
        await self._stop_component_effect(component)
        async with self._component_operation():
            await self._set_component_colors_owned(component, targets, duration)
            self._color_choices[component] += 1
        await self._persist_component_state()

    async def _set_component_colors_owned(
        self,
        component: str,
        targets: list[HSBK],
        duration: float,
        tile: list[HSBK] | None = None,
    ) -> None:
        """Compose/write after the caller has acquired operation ownership."""
        if tile is None:
            tile = await self._tile_colors_for_update()
        for position, colour in zip(self._component_positions(component), targets):
            tile[position] = colour
        await self._write_tile(tile, duration)
        self._left_dark.pop(component, None)
        self._set_stored_colors(component, targets)

    async def _turn_component_on(
        self,
        component: str,
        colors: HSBK | list[HSBK] | None,
        duration: float,
    ) -> None:
        """Restore one side, preloading colours if device power is off."""
        targets = (
            self._normalise_colors(
                component,
                colors,
                zero_message=f"Cannot turn on {component} with brightness=0",
            )
            if colors is not None
            else None
        )
        stopped = await self._stop_component_effect(component)
        async with self._component_operation():
            if await self._power_for_update() == 0:
                await self._light_component_from_off(
                    component, targets, duration, after_effect=stopped
                )
            else:
                # Adopt a new observation before selecting restoration colours;
                # an external change discovered by this read must win too.
                tile = await self._tile_colors_for_update()
                if targets is None:
                    targets = await self._determine_component_brightness(
                        component, tile
                    )
                await self._set_component_colors_owned(
                    component, targets, duration, tile
                )
                if colors is not None:
                    self._color_choices[component] += 1
        await self._persist_component_state()

    async def _light_component_from_off(
        self,
        component: str,
        targets: list[HSBK] | None,
        duration: float,
        *,
        after_effect: bool = False,
    ) -> list[HSBK]:
        """Preload one side, darken the other and power on; caller owns the op.

        Args:
            component: The light component to light
            targets: Its colors, or None to restore or infer them
            duration: Transition duration in seconds
            after_effect: Whether an effect was just stopped on it, which may
                have been drawing on the whole light

        Returns:
            The darkened light component's colours from before
        """
        chosen = targets is not None
        tile = await self._tile_colors_for_update()
        if targets is None:
            targets = await self._determine_component_brightness(component, tile)
        other = self._other_component(component)
        other_positions = self._component_positions(other)
        other_colours = [tile[p] for p in other_positions]
        for position, colour in zip(self._component_positions(component), targets):
            tile[position] = colour
        for position in other_positions:
            tile[position] = self._unlit(tile[position])
        preload = duration if self._pending_power.transitioning() else 0.0
        await self._write_tile(tile, preload)
        # The tile is confirmed even if the subsequent power write fails.
        self._set_stored_colors(component, targets)
        if chosen:
            self._color_choices[component] += 1
        # What an effect drew on the other side is not a color anyone chose.
        drawn = after_effect or other in self._animating_components()
        if not drawn and not is_dark(other_colours):
            self._set_stored_colors(other, other_colours)
        await self._write_power(True, duration)
        return other_colours

    @staticmethod
    def _unlit(colour: HSBK) -> HSBK:
        """Preserve hue, saturation and kelvin while removing brightness."""
        return HSBK(colour.hue, colour.saturation, 0.0, colour.kelvin)

    async def _turn_component_off(
        self,
        component: str,
        colors: HSBK | list[HSBK] | None,
        duration: float,
    ) -> None:
        """Darken one side, or power off if the other side is already dark."""
        stored = (
            self._normalise_colors(
                component,
                colors,
                zero_message=(
                    "Provided colors cannot have brightness=0. "
                    "Omit the parameter to use current colors."
                ),
            )
            if colors is not None
            else None
        )
        stopped = await self._stop_component_effect(component)
        async with self._component_operation():
            tile = await self._tile_colors_for_update()
            positions = self._component_positions(component)
            current = [tile[p] for p in positions]
            # Darkening keeps the shown colours' hue, saturation and kelvin.
            # Dark cells copied from white stored colours under a saturated
            # effect frame switch the firmware to white mode, which flashes.
            dark_source = current if stopped and colors is None else None
            if stored is None:
                previous = self._stored_colors(component)
                # An effect's last frame is transient, never colours to keep.
                keep_previous = stopped or is_dark(current)
                stored = previous if keep_previous and previous is not None else current
            other = self._other_component(component)
            # Both light components share power: while an effect draws on the
            # other one, darken this side rather than powering the light off.
            other_dark = other not in self._animating_components() and is_dark(
                [tile[p] for p in self._component_positions(other)]
            )
            if other_dark:
                if stopped:
                    # The effect's next frame would have carried the other's
                    # latest change. It never comes, so send it here, over the
                    # power fade's time so no running fade is cut short.
                    await self._write_tile(tile, duration)
                await self._write_power(False, duration)
                # Turning the last lit component off is a component write even
                # though only the whole light's power goes out.
                self._clear_paint_record()
                # Power-off succeeded. Publish that progress before attempting
                # an optional second write; its failure cannot make us 'on'.
                self._known_tile = dict(enumerate(tile))
                self._publish_tile(tile)
                self._set_stored_colors(component, current)
                if colors is not None and duration == 0:
                    for position, colour, old in zip(positions, stored, current):
                        tile[position] = HSBK(
                            colour.hue, colour.saturation, old.brightness, colour.kelvin
                        )
                    await self._write_tile(tile, 0.0)
            else:
                for position, colour in zip(positions, dark_source or stored):
                    tile[position] = self._unlit(colour)
                await self._write_tile(tile, duration)
            # A caller's change outlives what an earlier effect's stop owes. A
            # stop that brought us here records its own debt afterwards.
            self._left_dark.pop(component, None)
            self._set_stored_colors(component, stored)
            if colors is not None:
                self._color_choices[component] += 1
        await self._persist_component_state()

    async def _determine_component_brightness(
        self, component: str, tile_colors: list[HSBK] | None = None
    ) -> list[HSBK]:
        """Restore, infer from the other side, or use 80% brightness.

        Inference itself updates only last-known tracking. An actual hardware
        read has its own observation adoption, independent of this calculation.
        """
        stored = self._stored_colors(component)
        if stored is not None and any(c.brightness > 0 for c in stored):
            return stored
        tile = (
            tile_colors
            if tile_colors is not None
            else await self._tile_colors_for_update()
        )
        other = self._other_component(component)
        current = [tile[p] for p in self._component_positions(component)]
        other_colours = [tile[p] for p in self._component_positions(other)]
        self._fields(component).write(self.state, current, "last_")
        self._fields(other).write(self.state, other_colours, "last_")
        source = stored if stored is not None else current
        average = sum(c.brightness for c in other_colours) / len(other_colours)
        brightness = average if average > 0 else 0.8
        return [HSBK(c.hue, c.saturation, brightness, c.kelvin) for c in source]

    async def set_power(self, level: bool | int, duration: float = 0.0) -> None:
        """Set whole-light power, capturing restoration colours on power-off."""
        if isinstance(level, bool):
            on = level
        elif isinstance(level, int):
            if level not in (0, _POWER_ON):
                raise ValueError(f"Power level must be 0 or 65535, got {level}")
            on = level != 0
        else:
            raise TypeError(f"Expected bool or int, got {type(level).__name__}")
        async with self._component_operation():
            if self._state is None:
                await self._initialize_state()
            tile = None if on else await self._tile_colors_for_update()
            # A whole-light effect's colors are not ones anyone chose.
            chosen = not effect_runner().runs_whole_light(self)
            await self._write_power(level, duration)
            if tile is not None:
                self._known_tile = dict(enumerate(tile))
                self._publish_tile(tile)
                if chosen:
                    for fields in self._component_fields:
                        self._set_stored_colors(
                            fields.name,
                            [tile[p] for p in self._component_positions(fields.name)],
                        )
        if not on:
            await self._persist_component_state()

    async def set_color(self, color: HSBK, duration: float = 0.0) -> None:
        """Set all zones, recording the completed write and restoration."""
        async with self._component_operation():
            # set_matrix_colors optimises uniform tiles through self.set_color.
            # The owning tile operation publishes state and restoration itself.
            if self._writing_tile:
                await super().set_color(color, duration)
                return
            self._observed_positions.clear()
            self._changed_positions.clear()
            # A whole-light effect can draw with SetColor, which is no color
            # anyone chose to remember.
            chosen = not effect_runner().runs_whole_light(self)
            try:
                await super().set_color(color, duration)
            except BaseException:
                self._pending_tile.clear()
                raise
            if self._device_chain:
                tile = [color] * self._device_chain[0].total_zones
                self._pending_tile.record(tile, duration)
                self._known_tile = dict(enumerate(tile))
            if not self._has_component_state():
                return
            for fields in self._component_fields:
                colours = [color] * len(self._component_positions(fields.name))
                self._set_component_state(fields.name, colours, stored=chosen)
                self._color_choices[fields.name] += chosen
            self._update_component_flags()
        await self._persist_component_state()

    def _adopt_tile_observation(
        self, tile_index: int, x: int, y: int, width: int, colors: list[HSBK]
    ) -> None:
        """Adopt just the reported rectangle, including partial State64 reads.

        Observations always update last-known and current colours. During our
        own transition they must not overwrite the target or restoration colours.
        Outside it, changed lit colours become restoration colours; when the
        entire side is dark, retain remembered brightness but adopt changed H/S/K.
        """
        if tile_index != 0 or not self._device_chain or not self._has_component_state():
            return
        tile = self._device_chain[0]
        if width <= 0 or x < 0 or y < 0:
            return
        observed = {}
        for offset, colour in enumerate(colors):
            row, column = y + offset // width, x + offset % width
            if row < tile.height and column < tile.width:
                observed[row * tile.width + column] = colour
        if len(self._state.tile_colors) == tile.total_zones:
            updated = list(self._state.tile_colors)
            for position, colour in observed.items():
                updated[position] = colour
            self._state.tile_colors = updated
        # Start a new pass at the origin or when rectangles repeat. A previous
        # read's tail must not complete this read's first half.
        if (x == 0 and y == 0) or self._observed_positions.intersection(observed):
            self._observed_positions.clear()
            self._changed_positions.clear()
        # Frames an effect draws, on a light component or on the whole light,
        # are not colors anyone chose to remember.
        protected = (
            bool(self._animating_components())
            or self._writing_tile
            or self._writing_power
            or self._pending_tile.get() is not None
            or self._pending_power.get() is not None
            or effect_runner().runs_whole_light(self)
        )
        for fields in self._component_fields:
            positions = self._component_positions(fields.name)
            if not any(position in observed for position in positions):
                continue
            current = fields.read(self.state)
            if current is None or len(current) != len(positions):
                continue
            last = fields.read(self.state, "last_")
            if last is None or len(last) != len(positions):
                last = list(current)
            previous_stored = self._stored_colors(fields.name)
            for index, position in enumerate(positions):
                if position not in observed:
                    continue
                colour = observed[position]
                baseline = self._known_tile.get(position)
                if baseline is None:
                    baseline = (
                        previous_stored[index]
                        if previous_stored is not None
                        else current[index]
                    )
                    differs = not hsk_matches(baseline, colour) or (
                        not is_dark([colour]) and baseline != colour
                    )
                else:
                    differs = baseline != colour
                if not protected:
                    self._observed_positions.add(position)
                    if differs:
                        self._changed_positions.add(position)
                current[index] = colour
                last[index] = colour
            fields.write(self.state, current)
            fields.write(self.state, last, "last_")
            complete = not protected and self._observed_positions.issuperset(positions)
            if complete:
                restored = (
                    list(previous_stored)
                    if previous_stored is not None
                    else list(current)
                )
                dark = is_dark(current)
                changed = False
                for index, position in enumerate(positions):
                    if position not in self._changed_positions:
                        continue
                    changed = True
                    colour = current[index]
                    brightness = (
                        restored[index].brightness if dark else colour.brightness
                    )
                    restored[index] = HSBK(
                        colour.hue, colour.saturation, brightness, colour.kelvin
                    )
                if changed:
                    self._set_stored_colors(fields.name, restored)
                self._known_tile.update(zip(positions, current))
                self._observed_positions.difference_update(positions)
                self._changed_positions.difference_update(positions)
        self._update_component_flags()

    async def apply_theme(
        self, theme: Theme, power_on: bool = False, duration: float = 0.0
    ) -> None:
        """Retain theme behaviour without an activity-wide scheduling lock."""
        if power_on and await self._power_for_update() == 0:
            preload = duration if self._pending_power.transitioning() else 0.0
            await super().apply_theme(theme, power_on=False, duration=preload)
            await self.set_power(True, duration)
        else:
            await super().apply_theme(theme, power_on=False, duration=duration)

    async def _mood_reading(self) -> tuple[bool, float]:
        """Trust a recent power write, as every other write here does."""
        color, _power, _label = await self.get_color()
        brightness = await self._shown_brightness(color.brightness)
        return await self._mood_power(), brightness

    async def _mood_power(self) -> bool:
        """Trust a recent power write, as every other write here does."""
        return await self._power_for_update() > 0

    async def _write_frames(
        self,
        tiles: list[TileInfo],
        frames: list[list[HSBK]],
        duration: float,
    ) -> None:
        """Write the one shared tile through the component-aware path."""
        await self._write_tile(self._to_painted(tiles[0], frames[0]), duration)
