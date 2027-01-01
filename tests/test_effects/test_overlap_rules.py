"""Overlap rules between whole-light and light component effects on one light.

A whole-light effect started over light component effects replaces them and
inherits each light component's original prior state. A light component
effect, a light component stop or a caller's light component write during a
whole-light effect moves the whole-light effect onto the other light
component, where it stays, on the canvas it started with.
"""

from __future__ import annotations

import asyncio
import socket
import struct
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, nullcontext
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from lifx.animation.animator import AnimatorStats
from lifx.color import HSBK
from lifx.devices.ceiling import CeilingLight
from lifx.devices.mirror import MirrorLight
from lifx.effects import EffectColorloop, EffectPulse
from lifx.effects.base import LIFXEffect
from lifx.effects.conductor import Conductor
from lifx.effects.frame_effect import FrameContext, FrameEffect
from lifx.effects.models import ParticipantKey, PreState, participant_key
from lifx.effects.overlap import inherit_components
from lifx.exceptions import LifxTimeoutError
from lifx.products import get_product
from lifx.protocol import packets
from lifx.theme import ThemeLibrary
from tests.test_devices import test_component_transitions as transitions
from tests.test_effects.conftest import EffectClock, SentFrames
from tests.test_products.test_hidden_cell_support import darkened

# Set64 colours start after the 36-byte header and the 10-byte payload prefix
# (tile index, length, rect and duration).
_SET64_COLOURS = 36 + 10

FRONT, BACK = 0, 1
BLUE = HSBK.from_protocol(HSBK(240, 1, 0.4, 3500).to_protocol())
GREEN = HSBK.from_protocol(HSBK(120, 1, 0.6, 3500).to_protocol())
AMBER = HSBK.from_protocol(HSBK(40, 0.8, 0.6, 2700).to_protocol())
RED = HSBK.from_protocol(HSBK(0, 1, 1, 3500).to_protocol())
WHITE = HSBK.from_protocol(HSBK(0, 0, 1, 4000).to_protocol())
DIM_BLUE = HSBK.from_protocol(HSBK(240, 1, 0.3, 3500).to_protocol())
VIOLET = HSBK.from_protocol(HSBK(280, 1, 0.8, 3500).to_protocol())

Colour = tuple[int, int, int, int]


class _Zones(FrameEffect):
    """Draws a distinct hue on each zone, recording each frame context."""

    def __init__(self, *, power_on: bool = False) -> None:
        super().__init__(power_on=power_on, fps=50.0)
        self.contexts: list[FrameContext] = []
        self.drawn = asyncio.Event()

    @property
    def name(self) -> str:
        return "zones"

    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        self.contexts.append(ctx)
        self.drawn.set()
        return [_zone_colour(ctx.device_index, i) for i in range(ctx.pixel_count)]


class _Solid(FrameEffect):
    """Paints every pixel one colour, recording each frame context."""

    def __init__(self, colour: HSBK, *, power_on: bool = False) -> None:
        super().__init__(power_on=power_on, fps=20.0)
        self.colour = colour
        self.contexts: list[FrameContext] = []
        self.drawn = asyncio.Event()

    @property
    def name(self) -> str:
        return "solid"

    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        self.contexts.append(ctx)
        self.drawn.set()
        return [self.colour] * ctx.pixel_count


class _SetsColor(LIFXEffect):
    """Sets the whole light's color once, drawing no frames."""

    def __init__(self, color: HSBK) -> None:
        super().__init__(power_on=False)
        self.color = color

    @property
    def name(self) -> str:
        return "sets color"

    async def async_play(self) -> None:
        await self.participants[0].set_color(self.color)
        await asyncio.Event().wait()


class _Counting(FrameEffect):
    """Counts its own frames per participant, drawing the count as a hue."""

    participant_state = ("_count",)

    def __init__(self) -> None:
        super().__init__(power_on=False, fps=20.0)
        self._count = 0
        self.counts: list[int] = []
        self.drawn = asyncio.Event()

    @property
    def name(self) -> str:
        return "counting"

    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        self._count += 1
        self.counts.append(self._count)
        self.drawn.set()
        return [HSBK(self._count % 360, 1, 0.5, 3500)] * ctx.pixel_count


def _zone_colour(device_index: int, zone: int) -> HSBK:
    return HSBK.from_protocol(
        HSBK(zone * 10 + device_index, 1, 0.5, 3500).to_protocol()
    )


def _zones(device_index: int = 0) -> list[Colour]:
    return [_zone_colour(device_index, k).as_tuple() for k in range(25)]


# Mirror: packet seam and in-memory wire


@pytest.fixture
def udp() -> Iterator[MagicMock]:
    """Capture the Animator's UDP datagrams; no acks ever arrive."""
    with patch.object(socket, "socket") as socket_class:
        sock = MagicMock()
        sock.recvfrom_into.side_effect = BlockingIOError
        socket_class.return_value = sock
        yield sock


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> transitions.Rig:
    return _frozen_rig(267, monkeypatch)


def _frozen_rig(product: int, monkeypatch: pytest.MonkeyPatch) -> transitions.Rig:
    # The rig freezes the component clock, so settle delays must not wait on it.
    for module in ("state_manager", "base", "conductor"):
        for name in (
            "COLOR_UPDATE_SETTLE_DELAY",
            "ZONE_UPDATE_SETTLE_DELAY",
            "POWER_ON_SETTLE_DELAY",
            "POWER_ON_TRANSITION_DURATION",
        ):
            monkeypatch.setattr(f"lifx.effects.{module}.{name}", 0, raising=False)
    rig = transitions.build_rig(product, monkeypatch)
    rig.light._capabilities = get_product(product)
    # These tests are about ring behaviour, not placement: frame pixel k on front
    # zone k.
    if isinstance(rig.light, MirrorLight):
        rig.light.ring_origin = 0
    return rig


def _sent_tiles(udp: MagicMock) -> list[list[Colour]]:
    """Decode every Set64 the Animator sent over its UDP socket."""
    tiles = []
    for call in udp.sendto.call_args_list:
        data = bytes(call.args[0])
        if struct.unpack_from("<H", data, 32)[0] != packets.Tile.Set64.PKT_TYPE:
            continue
        flat = struct.unpack_from("<256H", data, _SET64_COLOURS)
        tiles.append([tuple(flat[i : i + 4]) for i in range(0, 256, 4)])
    return tiles


def _ring(tile: list[Colour], rig: transitions.Rig, side: int) -> list[Colour]:
    """A ring as an effect draws it: clockwise from zone 0, viewed from the front.

    The back ring's zones run anticlockwise, so it is read in reverse, which
    puts back index 24 - k level with front zone k.
    """
    ring = [tile[p] for p in rig.positions[side]]
    if side == BACK:
        return ring[::-1]
    return ring


def _on_wire(rig: transitions.Rig, side: int) -> list[HSBK]:
    return [rig.wire.colours[p] for p in rig.positions[side]]


async def _drawn(effect: _Zones | _Solid) -> None:
    """Wait for the effect's next frame.

    The rig freezes the clock, so the frame loop only wakes when it moves.
    """
    await asyncio.wait_for(effect.drawn.wait(), 1)


async def _next_frame(rig: transitions.Rig, effect: _Zones | _Solid) -> None:
    """Move the frozen clock on so the frame loop draws one more frame.

    No acks arrive, so the step also outlasts the ack gate's probe expiry.
    """
    effect.drawn.clear()
    rig.clock[0] += 2.0
    await _drawn(effect)


async def _amber_front_blue_back(rig: transitions.Rig) -> None:
    await rig.light.set_front_colors(AMBER)
    await rig.light.set_back_colors(BLUE)
    rig.settle()


class TestMirrorOverlapRules:
    async def test_a_whole_light_effect_replaces_ring_effects(
        self, rig: transitions.Rig, udp: MagicMock
    ):
        mirror = rig.light
        await _amber_front_blue_back(rig)
        stored = (rig.colours(FRONT, "stored_"), rig.colours(BACK, "stored_"))
        rings = Conductor()
        front, back = _Solid(GREEN), _Solid(VIOLET)
        await rings.start(front, [mirror.front])
        await _drawn(front)
        await rings.start(back, [mirror.back])
        await _drawn(back)

        whole = _Zones()
        conductor = Conductor()
        await conductor.start(whole, [mirror])
        await _drawn(whole)

        assert rings.effect(mirror.front) is None
        assert rings.effect(mirror.back) is None
        assert conductor.effect(mirror) is whole
        await _next_frame(rig, whole)
        tile = _sent_tiles(udp)[-1]
        # Both rings are the Mirror's one participant, so they match.
        assert _ring(tile, rig, FRONT) == _zones(0)
        assert _ring(tile, rig, BACK) == _zones(0)

        # Stopping it restores what was there before any effect started.
        await conductor.stop([mirror])

        assert _on_wire(rig, FRONT) == [AMBER] * 25
        assert _on_wire(rig, BACK) == [BLUE] * 25
        assert rig.wire.power == 65535
        assert (rig.colours(FRONT, "stored_"), rig.colours(BACK, "stored_")) == stored

    async def test_a_ring_effect_moves_a_whole_light_effect_onto_the_other_ring(
        self, rig: transitions.Rig, udp: MagicMock
    ):
        mirror = rig.light
        await _amber_front_blue_back(rig)
        whole = _Zones()
        conductor = Conductor()
        await conductor.start(whole, [mirror])
        await _drawn(whole)

        back = _Solid(GREEN)
        await mirror.back.start_effect(back)
        await _drawn(back)

        assert conductor.effect(mirror) is None
        assert conductor.effect(mirror.front) is whole
        await _next_frame(rig, whole)
        tile = _sent_tiles(udp)[-1]
        assert _ring(tile, rig, FRONT) == _zones(0)
        assert _ring(tile, rig, BACK) == [GREEN.as_tuple()] * 25
        ctx = whole.contexts[-1]
        assert (ctx.pixel_count, ctx.canvas_width, ctx.wraps) == (25, 25, True)
        assert conductor.get_last_frame(mirror.front) == [
            _zone_colour(0, k) for k in range(25)
        ]

        # The moved effect restores its ring's colours from before it started.
        await mirror.front.stop_effect()

        assert conductor.effect(mirror.front) is None
        assert _on_wire(rig, FRONT) == [AMBER] * 25
        # The back's effect inherited its ring's original prior state too.
        await mirror.back.stop_effect()
        assert _on_wire(rig, BACK) == [BLUE] * 25
        assert _on_wire(rig, FRONT) == [AMBER] * 25

    async def test_a_moved_effect_stays_on_its_ring(
        self, rig: transitions.Rig, udp: MagicMock
    ):
        mirror = rig.light
        await _amber_front_blue_back(rig)
        whole = _Zones()
        conductor = Conductor()
        await conductor.start(whole, [mirror])
        await _drawn(whole)
        front = _Solid(GREEN)
        await mirror.front.start_effect(front)
        await _drawn(front)

        await mirror.front.stop_effect()
        await _next_frame(rig, whole)

        assert conductor.effect(mirror) is None
        assert conductor.effect(mirror.back) is whole
        tile = _sent_tiles(udp)[-1]
        assert _ring(tile, rig, FRONT) == [AMBER.as_tuple()] * 25
        # The back ring keeps the index the Mirror had.
        assert _ring(tile, rig, BACK) == _zones(0)
        assert whole.contexts[-1].pixel_count == 25

        await mirror.back.stop_effect()
        assert _on_wire(rig, BACK) == [BLUE] * 25

    async def test_stopping_a_ring_leaves_the_whole_light_effect_on_the_other(
        self, rig: transitions.Rig, udp: MagicMock
    ):
        mirror = rig.light
        await _amber_front_blue_back(rig)
        whole = _Zones()
        conductor = Conductor()
        await conductor.start(whole, [mirror])
        await _drawn(whole)

        await mirror.front.stop_effect()

        assert conductor.effect(mirror.back) is whole
        assert _on_wire(rig, FRONT) == [AMBER] * 25
        await _next_frame(rig, whole)
        tile = _sent_tiles(udp)[-1]
        assert _ring(tile, rig, FRONT) == [AMBER.as_tuple()] * 25
        # The back ring keeps the index the Mirror had.
        assert _ring(tile, rig, BACK) == _zones(0)

        await conductor.stop([mirror.back])
        assert _on_wire(rig, BACK) == [BLUE] * 25

    async def test_a_ring_write_moves_the_whole_light_effect_onto_the_other_ring(
        self, rig: transitions.Rig, udp: MagicMock
    ):
        mirror = rig.light
        await _amber_front_blue_back(rig)
        whole = _Zones()
        conductor = Conductor()
        await conductor.start(whole, [mirror])
        await _drawn(whole)

        await mirror.set_front_colors(GREEN)
        await _next_frame(rig, whole)

        assert conductor.effect(mirror.back) is whole
        tile = _sent_tiles(udp)[-1]
        assert _ring(tile, rig, FRONT) == [GREEN.as_tuple()] * 25
        assert _ring(tile, rig, BACK) == _zones(0)
        assert rig.colours(FRONT, "stored_") == [GREEN] * 25

        await mirror.back.stop_effect()
        assert _on_wire(rig, BACK) == [BLUE] * 25
        assert _on_wire(rig, FRONT) == [GREEN] * 25

    async def test_a_moved_ring_keeps_its_simulation(
        self, rig: transitions.Rig, udp: MagicMock
    ):
        mirror = rig.light
        await _amber_front_blue_back(rig)
        whole = _Counting()
        conductor = Conductor()
        await conductor.start(whole, [mirror])
        for _ in range(3):
            await _next_frame(rig, whole)
        # Both rings show one count, drawn once a frame.
        front_count = whole.counts[-1]
        assert whole.counts[-3:] == [front_count - 2, front_count - 1, front_count]

        await mirror.back.start_effect(_Solid(GREEN))
        await _next_frame(rig, whole)

        # The front ring carries on counting rather than starting again.
        assert whole.counts[-1] == front_count + 1
        await mirror.front.stop_effect()
        await mirror.back.stop_effect()


async def test_a_moved_ceiling_keeps_its_simulation_beside_other_lights(
    monkeypatch: pytest.MonkeyPatch, udp: MagicMock
):
    first = _frozen_rig(201, monkeypatch)
    # The second rig's clock is the one both lights' frames run on.
    second = _frozen_rig(201, monkeypatch)
    second.light.serial = "d073d5000002"
    conductor = Conductor()
    whole = _Counting()
    await conductor.start(whole, [first.light, second.light])
    for _ in range(3):
        await _next_frame(second, whole)
    # Each light counts its own frames; the second light draws last.
    first_count, second_count = whole.counts[-2:]

    await first.light.downlight.start_effect(_Solid(RED))
    await _next_frame(second, whole)

    # The first light, now on its uplight, and the second carry on counting.
    assert whole.counts[-2:] == [first_count + 1, second_count + 1]
    assert conductor.effect(first.light.uplight) is whole
    await conductor.stop([first.light, second.light])
    await first.light.downlight.stop_effect()


# Ceiling: the embedded emulator

UPLIGHT = 127
DOWNLIGHT = 127  # zones 0-126 of the 16x8 tile


async def _eventually(check: Callable[[], Awaitable[bool]]) -> None:
    for _ in range(50):
        if await check():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("condition never held")


async def _powered_on(light: CeilingLight) -> None:
    """Wait for the power-on fade an effect starts on a light that was off."""

    async def on() -> bool:
        return await light.get_power() == 65535

    await _eventually(on)


async def _tile(ceiling: CeilingLight) -> list[HSBK]:
    return (await ceiling.get_all_tile_colors())[0]


async def _prepare(ceiling: CeilingLight) -> None:
    """Both components lit in known colours, settled."""
    await ceiling.stop_effect()
    await ceiling.set_power(True)
    await ceiling.set_uplight_color(DIM_BLUE)
    await ceiling.set_downlight_colors([GREEN] * DOWNLIGHT)
    await asyncio.sleep(0.6)  # let the pending write settle


@asynccontextmanager
async def _stopping(light: CeilingLight | MirrorLight) -> AsyncIterator[None]:
    """Stop the light's effects at the end, even if the test fails.

    The light outlives the test, so an effect left on it would still be there,
    on a closed event loop, when the next test starts.
    """
    async with light:
        try:
            yield
        finally:
            await light.stop_effect()


@asynccontextmanager
async def _prepared(ceiling: CeilingLight) -> AsyncIterator[CeilingLight]:
    """The light, prepared, with its effects stopped at the end."""
    async with _stopping(ceiling):
        await _prepare(ceiling)
        yield ceiling


async def _shows(ceiling: CeilingLight, uplight: HSBK, downlight: HSBK) -> None:
    async def check() -> bool:
        tile = await _tile(ceiling)
        plain = [downlight] * DOWNLIGHT
        drawn = darkened([downlight] * 128, 201)[:DOWNLIGHT]
        return tile[UPLIGHT] == uplight and tile[:DOWNLIGHT] in (plain, drawn)

    await _eventually(check)


def _counted(effect: _Counting, frames: int) -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        return len(effect.counts) >= frames

    return check


@pytest.mark.emulator
class TestCeilingOverlapRules:
    async def test_a_whole_light_effect_replaces_component_effects(
        self, ceiling_device
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            components = Conductor()
            await components.start(_Solid(RED), [ceiling.uplight])
            await components.start(_Solid(WHITE), [ceiling.downlight])
            await _shows(ceiling, RED, WHITE)

            conductor = Conductor()
            whole = _Solid(VIOLET)
            await conductor.start(whole, [ceiling])

            assert components.effect(ceiling.uplight) is None
            assert components.effect(ceiling.downlight) is None
            await _shows(ceiling, VIOLET, VIOLET)
            for _ in range(5):  # no component effect draws over it
                assert await _tile(ceiling) == darkened([VIOLET] * 128, 201)
                await asyncio.sleep(0.05)

            await conductor.stop([ceiling])

            assert await ceiling.get_uplight_color() == DIM_BLUE
            assert await ceiling.get_downlight_colors() == [GREEN] * DOWNLIGHT
            assert ceiling.state.stored_uplight_color == DIM_BLUE
            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT

    async def test_a_whole_light_effect_inherits_a_component_s_dark_light(
        self, ceiling_device
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.set_power(False)
            await ceiling.uplight.start_effect(_Solid(RED, power_on=True))

            async def uplight_red() -> bool:
                return (await _tile(ceiling))[UPLIGHT] == RED

            await _eventually(uplight_red)
            await _powered_on(ceiling)

            await ceiling.start_effect(_Solid(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)
            await ceiling.stop_effect()

            # The light was off before any effect started.
            assert await ceiling.get_power() == 0

    async def test_a_downlight_effect_moves_a_whole_light_effect_to_the_uplight(
        self, ceiling_device
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            conductor = Conductor()
            whole = _Solid(VIOLET)
            await conductor.start(whole, [ceiling])
            await _shows(ceiling, VIOLET, VIOLET)

            await ceiling.downlight.start_effect(_Solid(RED))

            assert conductor.effect(ceiling) is None
            assert conductor.effect(ceiling.uplight) is whole
            await _shows(ceiling, VIOLET, RED)
            # Its canvas keeps the size it started with.
            ctx = whole.contexts[-1]
            assert (ctx.pixel_count, ctx.canvas_width, ctx.canvas_height) == (
                128,
                16,
                8,
            )

            # Stopping the moved effect restores the uplight's original colour.
            await ceiling.uplight.stop_effect()
            await _shows(ceiling, DIM_BLUE, RED)
            assert await ceiling.get_uplight_color() == DIM_BLUE

            # The downlight effect inherited its original prior state.
            await ceiling.downlight.stop_effect()
            assert await ceiling.get_downlight_colors() == [GREEN] * DOWNLIGHT

    async def test_an_uplight_effect_moves_a_whole_light_effect_to_the_downlight(
        self, ceiling_device
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            conductor = Conductor()
            whole = _Solid(VIOLET)
            await conductor.start(whole, [ceiling])
            await _shows(ceiling, VIOLET, VIOLET)

            uplight = _Solid(RED)
            await ceiling.uplight.start_effect(uplight)
            await _shows(ceiling, RED, VIOLET)
            assert conductor.effect(ceiling.downlight) is whole

            # The moved effect stays on the downlight after the uplight stops.
            await ceiling.uplight.stop_effect()
            await _shows(ceiling, DIM_BLUE, VIOLET)
            assert conductor.effect(ceiling.downlight) is whole
            assert conductor.effect(ceiling) is None
            ctx = whole.contexts[-1]
            assert (ctx.canvas_width, ctx.canvas_height) == (16, 8)

            await conductor.stop([ceiling.downlight])
            assert await ceiling.get_downlight_colors() == [GREEN] * DOWNLIGHT
            assert await ceiling.get_uplight_color() == DIM_BLUE

    async def test_a_moved_effect_from_a_light_that_was_off_turns_off_again(
        self, ceiling_device
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.set_power(False)
            conductor = Conductor()
            whole = _Solid(VIOLET, power_on=True)
            await conductor.start(whole, [ceiling])
            await _shows(ceiling, VIOLET, VIOLET)

            await ceiling.uplight.start_effect(_Solid(RED))
            await _shows(ceiling, RED, VIOLET)

            await ceiling.downlight.stop_effect()
            assert not ceiling.downlight_is_on
            assert await ceiling.get_power() == 65535
            await ceiling.uplight.stop_effect()
            assert await ceiling.get_power() == 0

    @pytest.mark.parametrize("first", ["uplight", "downlight"])
    async def test_a_light_that_was_off_keeps_its_picture_after_stopping_in_turn(
        self, ceiling_device, first
    ):
        """The component stopped first comes back at the next power-on too."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.set_power(False)
            await ceiling.start_effect(_Solid(VIOLET, power_on=True))
            await _shows(ceiling, VIOLET, VIOLET)
            await _powered_on(ceiling)

            last = "downlight" if first == "uplight" else "uplight"
            await getattr(ceiling, first).stop_effect()
            await getattr(ceiling, last).stop_effect()

            assert await ceiling.get_power() == 0
            await asyncio.sleep(0.6)
            assert await _tile(ceiling) == [GREEN] * DOWNLIGHT + [DIM_BLUE]

    async def test_components_turned_off_in_one_frame_all_stay_dark(
        self, ceiling_device, monkeypatch
    ):
        """The power-off does not overtake the write that darkened the first.

        A held component's change goes out with the effect's next frame. The
        last component can power the light off before that frame.
        """
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.start_effect(_Solid(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)
            # No frame leaves between the two calls, however long they take.
            held_back = MagicMock(return_value=AnimatorStats(0, 0.0))
            monkeypatch.setattr(ceiling.animator, "_send_slot", held_back)

            await ceiling.turn_uplight_off()
            await ceiling.turn_downlight_off()

            assert await ceiling.get_power() == 0
            await asyncio.sleep(0.6)
            tile = await _tile(ceiling)
            assert tile[DOWNLIGHT].brightness == 0
            # Its colors stay on the tile for the next power-on.
            assert any(color.brightness > 0 for color in tile[:DOWNLIGHT])

    async def test_a_component_left_dark_stays_dark_after_the_next_power_on(
        self, ceiling_device
    ):
        """Colors an earlier effect owed a component do not outlive its run."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.set_power(False)
            await ceiling.start_effect(_Solid(VIOLET, power_on=True))
            await _shows(ceiling, VIOLET, VIOLET)
            await _powered_on(ceiling)
            await ceiling.uplight.stop_effect()
            await ceiling.turn_downlight_off()
            assert await ceiling.get_power() == 0
            await asyncio.sleep(0.6)

            await ceiling.downlight.start_effect(_Solid(RED, power_on=True))
            await _powered_on(ceiling)
            await ceiling.downlight.stop_effect()

            assert await ceiling.get_power() == 0
            await asyncio.sleep(0.6)
            assert (await _tile(ceiling))[DOWNLIGHT].brightness == 0

    @pytest.mark.parametrize("stopped_first", [True, False])
    @pytest.mark.parametrize("color", [VIOLET, DIM_BLUE])
    async def test_a_component_its_caller_turned_off_stays_dark(
        self, ceiling_device, color, stopped_first
    ):
        """Dark by the caller's choice, even in the color the light had before."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.set_power(False)
            if stopped_first:
                await ceiling.start_effect(_Solid(VIOLET, power_on=True))
                await _shows(ceiling, VIOLET, VIOLET)
                await _powered_on(ceiling)
                await ceiling.uplight.stop_effect()
            else:
                await ceiling.downlight.start_effect(_Solid(VIOLET, power_on=True))
                await _powered_on(ceiling)

            await ceiling.turn_uplight_on(color)
            await ceiling.turn_uplight_off()
            await ceiling.downlight.stop_effect()

            assert await ceiling.get_power() == 0
            await asyncio.sleep(0.6)
            assert (await _tile(ceiling))[DOWNLIGHT].brightness == 0

    async def test_turning_a_dark_component_off_in_a_color_keeps_it_dark(
        self, ceiling_device
    ):
        """Turning off a component a stop left dark is a caller's change too."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.set_power(False)
            await ceiling.start_effect(_Solid(VIOLET, power_on=True))
            await _shows(ceiling, VIOLET, VIOLET)
            await _powered_on(ceiling)
            await ceiling.uplight.stop_effect()

            await ceiling.turn_uplight_off(DIM_BLUE)
            await ceiling.downlight.stop_effect()

            assert await ceiling.get_power() == 0
            await asyncio.sleep(0.6)
            assert (await _tile(ceiling))[DOWNLIGHT].brightness == 0

    @pytest.mark.parametrize("last", ["uplight", "downlight"])
    async def test_effects_started_in_turn_from_off_restore_the_picture(
        self, ceiling_device, last
    ):
        """The second effect finds its component already dark for the first."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.set_power(False)
            await ceiling.downlight.start_effect(_Solid(RED, power_on=True))
            await _powered_on(ceiling)
            # An effect can power on a light that still reports its old power.
            await ceiling.set_power(True)
            await ceiling.uplight.start_effect(_Solid(VIOLET))
            await _shows(ceiling, VIOLET, RED)

            first = "downlight" if last == "uplight" else "uplight"
            await getattr(ceiling, first).stop_effect()
            await getattr(ceiling, last).stop_effect()

            assert await ceiling.get_power() == 0
            await asyncio.sleep(0.6)
            assert await _tile(ceiling) == [GREEN] * DOWNLIGHT + [DIM_BLUE]

    async def test_a_whole_light_effect_taking_over_from_off_restores_the_picture(
        self, ceiling_device
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.set_power(False)
            await ceiling.downlight.start_effect(_Solid(RED, power_on=True))
            await _powered_on(ceiling)
            await ceiling.start_effect(_Solid(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)

            await ceiling.stop_effect()

            assert await ceiling.get_power() == 0
            await asyncio.sleep(0.6)
            assert await _tile(ceiling) == [GREEN] * DOWNLIGHT + [DIM_BLUE]

    async def test_a_takeover_without_a_captured_tile_inherits_none(
        self, ceiling_device
    ):
        """A tile that could not be read is not made up from one component's."""
        async with ceiling_device as ceiling:
            uplight = PreState(power=False, color=RED, tile_colors=[[GREEN] * 128])
            prestates: dict[ParticipantKey, PreState] = {
                ceiling.serial: PreState(power=True, color=RED)
            }

            inherit_components(
                prestates, {ceiling.serial: (ceiling, {"uplight": uplight})}
            )

            assert prestates[ceiling.serial].tile_colors is None
            assert prestates[ceiling.serial].power is False

    async def test_a_tile_write_keeps_clear_of_the_last_frame(
        self, ceiling_device, monkeypatch
    ):
        """Firmware acknowledges but ignores a write on the heels of a frame.

        The emulator does not, so this checks when each packet leaves.
        """
        ceiling = ceiling_device
        async with _prepared(ceiling):
            sent: list[tuple[str, float]] = []
            deliver, write = ceiling.animator._send_slot, ceiling.set64

            def frame(*args, **kwargs):
                sent.append(("frame", time.monotonic()))
                return deliver(*args, **kwargs)

            async def set64(*args, **kwargs) -> None:
                sent.append(("write", time.monotonic()))
                await write(*args, **kwargs)

            monkeypatch.setattr(ceiling.animator, "_send_slot", frame)
            monkeypatch.setattr(ceiling, "set64", set64)
            effect = _Solid(RED)
            await ceiling.downlight.start_effect(effect)
            await _shows(ceiling, DIM_BLUE, RED)
            drawn = len(sent)
            async with asyncio.timeout(5):
                while len(sent) == drawn:
                    await asyncio.sleep(0)
            await ceiling.set_downlight_colors(GREEN)

            first = [kind for kind, _ in sent].index("write")
            assert sent[first - 1][0] == "frame"
            assert sent[first][1] - sent[first - 1][1] >= 0.045

    async def test_no_frame_leaves_while_a_tile_is_written(
        self, ceiling_device, monkeypatch
    ):
        """A frame due during the wait would put the write on its heels again.

        Frames go on streaming, so this reads the packets that really leave.
        """
        ceiling = ceiling_device
        async with _prepared(ceiling):
            effect = _Solid(VIOLET)
            await ceiling.start_effect(effect)
            await _shows(ceiling, VIOLET, VIOLET)

            sent: list[tuple[str, float]] = []
            write, copy = ceiling.set64, ceiling.copy_frame_buffer
            sock = ceiling.animator._socket
            assert sock is not None

            def sendto(*args) -> int:
                # A slow host: the wait counts from the last packet, not from
                # when the frame was begun.
                time.sleep(0.005)
                sent.append(("frame", time.monotonic()))
                return sock.sendto(*args)

            async def set64(*args, **kwargs) -> None:
                first_write = all(kind != "write" for kind, _ in sent)
                sent.append(("write", time.monotonic()))
                if first_write:
                    # Two more draws, so at least one whole frame falls due
                    # while the tile is being written.
                    drawn = len(effect.contexts)

                    async def drew_on() -> bool:
                        return len(effect.contexts) >= drawn + 2

                    await _eventually(drew_on)
                await write(*args, **kwargs)

            async def copy_frame_buffer(*args, **kwargs) -> None:
                sent.append(("write", time.monotonic()))
                await copy(*args, **kwargs)

            streaming = MagicMock(wraps=sock)
            streaming.sendto.side_effect = sendto
            monkeypatch.setattr(ceiling.animator, "_socket", streaming)
            monkeypatch.setattr(ceiling, "set64", set64)
            monkeypatch.setattr(ceiling, "copy_frame_buffer", copy_frame_buffer)

            async def frame_sent() -> bool:
                return bool(sent) and sent[-1][0] == "frame"

            for _ in range(3):
                sent.clear()
                await _eventually(frame_sent)
                await ceiling.set_matrix_colors(0, [GREEN] * DOWNLIGHT + [DIM_BLUE])

                kinds = [kind for kind, _ in sent]
                first = kinds.index("write")
                assert kinds[first:] == ["write"] * 3
                assert sent[first][1] - sent[first - 1][1] >= 0.045

            # The stream goes on once the tile is written.
            await _shows(ceiling, VIOLET, VIOLET)
            await ceiling.stop_effect()

    @pytest.mark.parametrize("off_first", [False, True])
    async def test_turning_a_component_on_restores_its_remembered_color(
        self, ceiling_device, off_first
    ):
        """The whole-light effect's frames are not colors anyone chose."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.start_effect(_Solid(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)

            if off_first:
                await ceiling.turn_uplight_off()
            await ceiling.turn_uplight_on()

            await _shows(ceiling, DIM_BLUE, VIOLET)

    async def test_a_color_loop_leaves_remembered_colors_alone(self, ceiling_device):
        """The loop sets the whole light's color, but its caller did not."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.start_effect(EffectColorloop(period=4, change=30))

            async def looping() -> bool:
                return (await _tile(ceiling))[UPLIGHT].hue != DIM_BLUE.hue

            await _eventually(looping)

            assert ceiling.state.stored_uplight_color == DIM_BLUE
            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT

    @pytest.mark.parametrize("on", ["light", "uplight", "downlight"])
    @pytest.mark.parametrize("loop", [False, True])
    async def test_powering_off_during_an_effect_keeps_remembered_colors(
        self, ceiling_device, on, loop
    ):
        """Power-off saves what the light shows, but not an effect's colors."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            target = ceiling if on == "light" else getattr(ceiling, on)
            before = await _tile(ceiling)
            await target.start_effect(
                EffectColorloop(period=4, change=30) if loop else _Solid(VIOLET)
            )

            async def drawing() -> bool:
                return await _tile(ceiling) != before

            await _eventually(drawing)
            await ceiling.set_power(False)

            assert ceiling.state.stored_uplight_color == DIM_BLUE
            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT

    @pytest.mark.parametrize("effect", ["whole", "downlight", "set_color"])
    async def test_a_component_lit_from_off_keeps_the_others_remembered_colors(
        self, ceiling_device, effect
    ):
        """The other one goes dark still showing what the effect drew on it."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            if effect == "downlight":
                await ceiling.downlight.start_effect(_Solid(VIOLET))
            else:
                await ceiling.start_effect(
                    _Solid(VIOLET) if effect == "whole" else _SetsColor(VIOLET)
                )
            uplight = DIM_BLUE if effect == "downlight" else VIOLET
            await _shows(ceiling, uplight, VIOLET)
            await ceiling.set_power(False)

            await ceiling.turn_uplight_on()

            assert ceiling.state.stored_uplight_color == DIM_BLUE
            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT

    @pytest.mark.parametrize("off_first", [False, True])
    @pytest.mark.parametrize("whole", ["frames", "set_color", "pulse"])
    async def test_an_effect_taking_a_component_keeps_the_others_remembered_colors(
        self, ceiling_device, whole, off_first
    ):
        """The other one still shows what the whole-light effect drew on it."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            before = await _tile(ceiling)
            await ceiling.start_effect(
                _Solid(VIOLET)
                if whole == "frames"
                else _SetsColor(VIOLET)
                if whole == "set_color"
                else EffectPulse(mode="breathe", period=4, cycles=5, color=AMBER)
            )

            async def drawing() -> bool:
                return await _tile(ceiling) != before

            await _eventually(drawing)
            if off_first:
                await ceiling.set_power(False)

            await ceiling.uplight.start_effect(_Solid(AMBER, power_on=True))

            assert await ceiling.get_power() > 0
            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT

    @pytest.mark.parametrize("frames", [False, True])
    async def test_replacing_a_component_effect_keeps_its_remembered_colors(
        self, ceiling_device, frames
    ):
        """The whole-light effect finds the other effect's last frame there."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.downlight.start_effect(_Solid(AMBER))
            await _shows(ceiling, DIM_BLUE, AMBER)

            await ceiling.start_effect(_Solid(VIOLET) if frames else _SetsColor(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)

            assert ceiling.state.stored_uplight_color == DIM_BLUE
            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT

    async def test_adding_a_component_to_an_effect_keeps_the_others_remembered_colors(
        self, ceiling_device, emulator_devices
    ):
        """As starting one on it does, when a whole-light effect gives way."""
        ceiling, elsewhere = ceiling_device, emulator_devices[6]
        async with elsewhere, _prepared(ceiling):
            conductor = Conductor()
            effect = _Solid(AMBER)
            await conductor.start(effect, [elsewhere])
            await ceiling.start_effect(_SetsColor(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)
            await ceiling.set_power(False)
            effect.power_on = True

            await conductor.add_lights(effect, [ceiling.uplight])

            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT
            await conductor.stop([elsewhere])

    @pytest.mark.parametrize("error", [LifxTimeoutError, asyncio.CancelledError])
    @pytest.mark.parametrize("step", ["_create_animators", "async_setup", "add_lights"])
    async def test_a_failed_takeover_keeps_remembered_colors(
        self, ceiling_device, emulator_devices, monkeypatch, step, error
    ):
        """The old effect is gone by then, leaving its colors on the light."""
        ceiling, elsewhere = ceiling_device, emulator_devices[6]
        async with elsewhere, _prepared(ceiling):
            conductor = Conductor()
            effect = _Solid(AMBER, power_on=True)
            if step == "add_lights":
                await conductor.start(effect, [elsewhere])
            await ceiling.start_effect(_SetsColor(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)
            await ceiling.set_power(False)

            failing = AsyncMock(side_effect=error("no answer"))
            on = effect if step == "async_setup" else conductor
            name = "_create_animators" if step == "add_lights" else step
            with monkeypatch.context() as patched:
                patched.setattr(on, name, failing)
                with pytest.raises(error):
                    if step == "add_lights":
                        await conductor.add_lights(effect, [ceiling.uplight])
                    else:
                        await conductor.start(effect, [ceiling.uplight])

            assert ceiling.state.stored_uplight_color == DIM_BLUE
            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT
            # Nor does reading back what the old effect left there change them.
            await ceiling.refresh_state()
            assert ceiling.state.stored_uplight_color == DIM_BLUE
            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT
            await conductor.stop([elsewhere])

    @pytest.mark.parametrize("fails", [False, True])
    @pytest.mark.parametrize(
        ("write", "remembered"),
        [
            (lambda c: c.set_downlight_colors(AMBER), AMBER),
            (lambda c: c.turn_downlight_on(AMBER), AMBER),
            (lambda c: c.turn_downlight_off(AMBER), AMBER),
            (lambda c: c.set_color(AMBER), AMBER),
            # Naming no color chooses none: what shows is the old effect's.
            (lambda c: c.turn_downlight_off(), GREEN),
        ],
        ids=["set", "on", "off", "whole light", "off, no color"],
    )
    async def test_a_color_chosen_during_a_takeover_is_remembered(
        self, ceiling_device, monkeypatch, write, remembered, fails
    ):
        """It is newer than the colors kept from before the takeover."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.start_effect(_SetsColor(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)
            effect = _Solid(AMBER)
            waiting, go = asyncio.Event(), asyncio.Event()

            async def slow_setup(_participants: object) -> None:
                waiting.set()
                await go.wait()
                if fails:
                    raise LifxTimeoutError("no answer")

            monkeypatch.setattr(effect, "async_setup", slow_setup)
            start = asyncio.create_task(ceiling.uplight.start_effect(effect))
            await asyncio.wait_for(waiting.wait(), 5)
            await write(ceiling)
            go.set()
            with pytest.raises(LifxTimeoutError) if fails else nullcontext():
                await start

            assert ceiling.state.stored_downlight_colors == [remembered] * DOWNLIGHT

    async def test_a_color_chosen_from_off_during_a_takeover_is_remembered(
        self, ceiling_device, monkeypatch
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.start_effect(_SetsColor(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)
            await ceiling.set_power(False)
            effect = _Solid(AMBER)

            async def setup(_participants: object) -> None:
                await ceiling.turn_downlight_on(AMBER)

            monkeypatch.setattr(effect, "async_setup", setup)
            await ceiling.uplight.start_effect(effect)

            assert ceiling.state.stored_uplight_color == DIM_BLUE
            assert ceiling.state.stored_downlight_colors == [AMBER] * DOWNLIGHT

    async def test_a_light_with_no_state_yet_takes_over_an_effect(self, ceiling_device):
        """A second object for the light has no remembered colors to keep."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.start_effect(_Solid(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)
            second = CeilingLight(ceiling.serial, ceiling.ip, ceiling.port)

            async with Conductor._keeping_colors([second.uplight]):
                pass

            assert second._stored_colors_snapshot() is None

    async def test_a_refresh_during_an_effect_keeps_remembered_colors(
        self, ceiling_device
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            await ceiling.start_effect(_Solid(VIOLET))
            await _shows(ceiling, VIOLET, VIOLET)
            await ceiling.refresh_state()

            assert ceiling.state.stored_uplight_color == DIM_BLUE
            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT

    async def test_a_start_cancelled_part_way_leaves_no_component_held(
        self, ceiling_device, monkeypatch
    ):
        """A held component's writes go to frames that nothing sends."""
        ceiling = ceiling_device
        async with _prepared(ceiling):
            borrow = ceiling._component_writer

            async def cancelled_on_the_downlight(component: str, *args, **kwargs):
                if component == "downlight":
                    raise asyncio.CancelledError
                return await borrow(component, *args, **kwargs)

            with monkeypatch.context() as patched:
                patched.setattr(
                    ceiling, "_component_writer", cancelled_on_the_downlight
                )
                with pytest.raises(asyncio.CancelledError):
                    await Conductor().start(
                        _Solid(VIOLET), [ceiling.uplight, ceiling.downlight]
                    )

            await ceiling.set_uplight_color(AMBER)
            await _shows(ceiling, AMBER, GREEN)

    async def test_an_effect_that_fails_to_set_up_leaves_no_component_held(
        self, ceiling_device, monkeypatch
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            effect = _Solid(VIOLET)
            failing = AsyncMock(side_effect=LifxTimeoutError("no answer"))
            monkeypatch.setattr(effect, "async_setup", failing)
            with pytest.raises(LifxTimeoutError):
                await ceiling.uplight.start_effect(effect)

            await ceiling.set_uplight_color(AMBER)
            await _shows(ceiling, AMBER, GREEN)

    async def test_stopping_a_component_leaves_the_whole_light_effect_on_the_other(
        self, ceiling_device
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            conductor = Conductor()
            whole = _Solid(VIOLET)
            await conductor.start(whole, [ceiling])
            await _shows(ceiling, VIOLET, VIOLET)

            await ceiling.downlight.stop_effect()

            assert conductor.effect(ceiling.uplight) is whole
            await _shows(ceiling, VIOLET, GREEN)
            assert await ceiling.get_downlight_colors() == [GREEN] * DOWNLIGHT

            await ceiling.stop_effect()
            assert await ceiling.get_uplight_color() == DIM_BLUE

    async def test_a_component_write_moves_the_whole_light_effect(self, ceiling_device):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            conductor = Conductor()
            whole = _Solid(VIOLET)
            await conductor.start(whole, [ceiling])
            await _shows(ceiling, VIOLET, VIOLET)

            await ceiling.set_uplight_color(AMBER)

            assert conductor.effect(ceiling.downlight) is whole
            await _shows(ceiling, AMBER, VIOLET)
            for _ in range(5):  # later frames keep the write
                assert (await _tile(ceiling))[UPLIGHT] == AMBER
                await asyncio.sleep(0.05)

            await ceiling.stop_effect()
            assert await ceiling.get_downlight_colors() == [GREEN] * DOWNLIGHT
            assert await ceiling.get_uplight_color() == AMBER

    async def test_a_moved_effect_keeps_its_simulation(self, ceiling_device):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            conductor = Conductor()
            whole = _Counting()
            await conductor.start(whole, [ceiling])
            await _eventually(_counted(whole, 3))
            before = whole.counts[-1]

            await ceiling.downlight.start_effect(_Solid(RED))
            whole.drawn.clear()
            await asyncio.wait_for(whole.drawn.wait(), 2)

            # The uplight's frames continue the count rather than restart it.
            assert whole.counts[-1] > before
            await ceiling.stop_effect()

    async def test_stopping_the_light_stops_a_moved_effect(self, ceiling_device):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            conductor = Conductor()
            whole = _Solid(VIOLET)
            await conductor.start(whole, [ceiling])
            await _shows(ceiling, VIOLET, VIOLET)
            downlight = _Solid(RED)
            await conductor.start(downlight, [ceiling.downlight])
            await _shows(ceiling, VIOLET, RED)

            await conductor.stop([ceiling])

            assert conductor.effect(ceiling.uplight) is None
            assert conductor.effect(ceiling.downlight) is None
            assert await ceiling.get_uplight_color() == DIM_BLUE
            assert await ceiling.get_downlight_colors() == [GREEN] * DOWNLIGHT
            for _ in range(5):  # no effect draws on any more
                assert (await _tile(ceiling))[UPLIGHT] == DIM_BLUE
                await asyncio.sleep(0.05)

    async def test_removing_the_light_removes_a_moved_effect(self, ceiling_device):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            conductor = Conductor()
            whole = _Solid(VIOLET)
            await conductor.start(whole, [ceiling])
            await _shows(ceiling, VIOLET, VIOLET)
            await ceiling.set_downlight_colors(WHITE)
            await _shows(ceiling, VIOLET, WHITE)

            await conductor.remove_lights([ceiling])

            assert conductor.effect(ceiling.uplight) is None
            assert await ceiling.get_uplight_color() == DIM_BLUE
            assert await ceiling.get_downlight_colors() == [WHITE] * DOWNLIGHT

    async def test_a_component_effect_takes_the_light_from_a_waveform_effect(
        self, ceiling_device
    ):
        ceiling = ceiling_device
        async with _prepared(ceiling):
            conductor = Conductor()
            pulse = EffectPulse(mode="breathe", period=5.0, cycles=10)
            await conductor.start(pulse, [ceiling])

            # A caller's write to a light component leaves a waveform alone.
            await ceiling.set_uplight_color(AMBER)
            assert conductor.effect(ceiling) is pulse

            # An effect on a light component cannot share the light with it.
            await ceiling.downlight.start_effect(_Solid(RED))
            assert conductor.effect(ceiling) is None
            assert conductor.effect(ceiling.uplight) is None

            await ceiling.stop_effect()


@pytest.mark.emulator
class TestMirrorPowerOffFade:
    async def test_turning_the_last_component_off_does_not_cut_a_fade_short(
        self, mirror_device
    ):
        """The other component goes on fading while the power fades off.

        On a Mirror because the emulator applies a frame buffer copy, which a
        128-zone Ceiling needs, at once instead of fading it.
        """
        mirror = mirror_device
        async with _stopping(mirror):
            await mirror.set_power(True)
            await mirror.set_front_colors(VIOLET)
            await mirror.set_back_colors(GREEN)
            await asyncio.sleep(0.6)  # let the pending write settle
            front = mirror._component_positions("front")

            async def front_brightness() -> float:
                tile = (await mirror.get_all_tile_colors())[0]
                return max(tile[position].brightness for position in front)

            effect = _Solid(RED)
            await mirror.back.start_effect(effect)
            await asyncio.wait_for(effect.drawn.wait(), 5)

            await mirror.turn_front_off(duration=2.0)
            await asyncio.sleep(0.4)
            await mirror.turn_back_off(duration=2.0)
            await asyncio.sleep(0.15)
            assert await front_brightness() > 0.1

            await asyncio.sleep(2.2)
            assert await mirror.get_power() == 0
            assert await front_brightness() == 0


def _shown(frame: list[float], brightness: float) -> None:
    assert frame == pytest.approx([brightness] * len(frame), abs=2e-5)


@pytest.mark.emulator
class TestLevelsOnComponents:
    """A light component has its own level, and keeps one that moves onto it."""

    @pytest.mark.parametrize("product", ["ceiling", "mirror"])
    async def test_a_moved_effect_takes_its_level_and_fade_along(
        self, request, product: str, effect_clock: EffectClock, sent_frames: SentFrames
    ) -> None:
        light = request.getfixturevalue(f"{product}_device")
        first, second = (
            (light.downlight, light.uplight)
            if product == "ceiling"
            else (light.front, light.back)
        )
        conductor = Conductor()
        async with light, _stopping(light):
            await light.set_power(True)
            whole = _Solid(RED)
            await conductor.start(whole, [light])
            await conductor.set_brightness(light, 0.2, duration=4)
            effect_clock.advance(2)

            await conductor.start(_Solid(WHITE), [first])

            assert conductor.brightness(light) is None
            _shown(await sent_frames.next(light, second.name), 0.6)
            # The one that took its share carries on from what it showed
            _shown(await sent_frames.next(light, first.name), 0.6)
            await conductor.set_brightness(first, 0.9)
            effect_clock.advance(2)
            _shown(await sent_frames.next(light, second.name), 0.2)
            _shown(await sent_frames.next(light, first.name), 0.9)
            # Each keeps its own record of what it shows
            effect_clock.advance(1)
            runs = conductor._running
            assert [
                runs[participant_key(light, part.name)].shown.at(effect_clock.now)
                for part in (first, second)
            ] == [0.9, 0.2]

    async def test_a_moved_colorloop_fades_on_from_what_it_wrote(
        self, ceiling_device, effect_clock: EffectClock
    ) -> None:
        """It writes again at once on the light component it moved onto."""
        conductor = Conductor()
        async with _prepared(ceiling_device) as ceiling:
            await conductor.start(
                EffectColorloop(period=60, change=60, brightness=0.8), [ceiling]
            )
            for _ in range(200):
                if conductor.get_last_frame(ceiling):
                    break
                await asyncio.sleep(0.01)
            effect_clock.advance(9.9)
            await asyncio.sleep(0.1)
            before = conductor.get_last_frame(ceiling)
            assert before is not None

            await conductor.start(_Solid(WHITE), [ceiling.uplight])
            await conductor.stop([ceiling.uplight])
            for _ in range(200):
                moved = conductor.get_last_frame(ceiling.downlight)
                if moved:
                    break
                await asyncio.sleep(0.01)

            assert moved is not None
            assert moved[0].brightness == pytest.approx(before[0].brightness, abs=0.01)
            assert moved[0].hue == pytest.approx(before[0].hue, abs=1)
            await conductor.stop([ceiling.downlight])

    async def test_components_restore_at_their_own_levels(self, ceiling_device) -> None:
        """Stored colors follow, so turning one back on shows the same."""
        conductor = Conductor()
        async with _prepared(ceiling_device) as ceiling:
            await conductor.start(_Solid(RED), [ceiling.uplight, ceiling.downlight])
            await conductor.set_brightness(ceiling.uplight, 0.1)

            await conductor.stop([ceiling.uplight, ceiling.downlight])

            await _shows(ceiling, DIM_BLUE.with_brightness(0.1), GREEN)
            assert ceiling.state.stored_uplight_color == DIM_BLUE.with_brightness(0.1)
            assert ceiling.state.stored_downlight_colors == [GREEN] * DOWNLIGHT

    async def test_a_whole_light_effect_restores_each_components_own_level(
        self, ceiling_device, effect_clock: EffectClock, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        async with _prepared(ceiling_device) as ceiling:
            await conductor.start(_Solid(RED), [ceiling.uplight, ceiling.downlight])
            await conductor.set_brightness(ceiling.uplight, 0.6)
            await conductor.set_brightness(ceiling.downlight, 0.2)

            await Conductor().start(whole := _Solid(WHITE), [ceiling])

            # Each light component had its own level, so the light has neither
            _shown(await sent_frames.next(ceiling), 1.0)
            assert whole.conductor is not None
            await whole.conductor.stop([ceiling])
            await _shows(
                ceiling, DIM_BLUE.with_brightness(0.6), GREEN.with_brightness(0.2)
            )

    async def test_a_component_leaving_a_whole_light_effect_gets_its_level(
        self, ceiling_device, effect_clock: EffectClock, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        async with _prepared(ceiling_device) as ceiling:
            await conductor.start(_Solid(RED), [ceiling])
            await conductor.set_brightness(ceiling, 0.5)

            await ceiling.downlight.stop_effect()

            _shown(await sent_frames.next(ceiling, "uplight"), 0.5)
            await conductor.stop([ceiling.uplight])
            await _shows(
                ceiling, DIM_BLUE.with_brightness(0.5), GREEN.with_brightness(0.5)
            )

    async def test_a_dark_component_stays_dark_with_its_stored_color(
        self, ceiling_device
    ) -> None:
        conductor = Conductor()
        async with _prepared(ceiling_device) as ceiling:
            await ceiling.turn_uplight_off()
            await asyncio.sleep(0.6)
            await conductor.start(_Solid(RED), [ceiling])
            await conductor.set_brightness(ceiling, 0.5)

            await conductor.stop([ceiling])

            assert ceiling.uplight_is_on is False
            await ceiling.turn_uplight_on()
            assert await ceiling.get_uplight_color() == DIM_BLUE

    async def test_a_mood_starts_from_the_level_last_set(
        self, emulator_devices
    ) -> None:
        """A mood takes the light out of its run, and owes what the run owed."""
        light = emulator_devices.devices[0]
        conductor = Conductor()
        async with light:
            await light.set_power(True)
            await light.set_color(GREEN)
            await conductor.start(_Solid(RED), [light])
            await conductor.set_brightness(light, 0.25)

            await light.animate_mood(ThemeLibrary.get("arctic"))
            await light.stop_effect()

            color, _, _ = await light.get_color()
            assert color == GREEN.with_brightness(0.25)
