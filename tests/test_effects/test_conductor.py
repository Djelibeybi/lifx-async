"""Tests for Conductor dynamic light management (add_lights/remove_lights)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from lifx.animation.animator import AnimatorStats, AnimatorWriter
from lifx.color import HSBK
from lifx.devices.light import Light
from lifx.devices.matrix import MatrixLight
from lifx.devices.multizone import MultiZoneLight
from lifx.effects import EffectColorloop, EffectPulse
from lifx.effects.base import LIFXEffect
from lifx.effects.conductor import Conductor
from lifx.effects.frame_effect import FrameContext, FrameEffect
from lifx.effects.models import PreState, RunningEffect, participant_key
from lifx.effects.participants import resolve
from tests.test_effects.conftest import EffectClock, SentFrames

if TYPE_CHECKING:
    from lifx.effects.participants import Participant


def _make_color_light(serial: str, ip: str = "192.168.1.100") -> MagicMock:
    """Create a mock color light."""
    light = MagicMock(spec=Light)
    light.serial = serial
    light.ip = ip
    light.port = 56700

    capabilities = MagicMock()
    capabilities.has_color = True
    capabilities.has_multizone = False
    capabilities.has_matrix = False
    light.capabilities = capabilities
    light.ensure_capabilities = AsyncMock()

    light.get_power = AsyncMock(return_value=True)
    light.get_color = AsyncMock(
        return_value=(
            HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=3500),
            65535,
            "Test Light",
        )
    )
    light.set_color = AsyncMock()
    light.set_power = AsyncMock()

    return light


class _SimpleFrameEffect(FrameEffect):
    """Minimal frame effect for testing."""

    def __init__(self) -> None:
        super().__init__(power_on=True, fps=20.0, duration=None)

    @property
    def name(self) -> str:
        return "test"

    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        return [
            HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)
        ] * ctx.pixel_count

    async def is_light_compatible(self, light: Light) -> bool:
        if light.capabilities is None:
            await light.ensure_capabilities()
        return light.capabilities.has_color if light.capabilities else False


@pytest.fixture
def conductor() -> Conductor:
    """Create a Conductor instance."""
    return Conductor()


@pytest.fixture
def light1() -> MagicMock:
    """Create first mock light."""
    return _make_color_light("d073d5000001", "192.168.1.100")


@pytest.fixture
def light2() -> MagicMock:
    """Create second mock light."""
    return _make_color_light("d073d5000002", "192.168.1.101")


@pytest.fixture
def light3() -> MagicMock:
    """Create third mock light."""
    return _make_color_light("d073d5000003", "192.168.1.102")


async def _start_effect_with_mock_animators(
    conductor: Conductor, effect: FrameEffect, lights: list[MagicMock]
) -> None:
    """Start an effect with mock animators to avoid real UDP."""
    with patch.object(conductor, "_create_animators") as mock_create:
        animators = []
        for _ in lights:
            animator = MagicMock()
            animator.pixel_count = 1
            animator.canvas_width = 1
            animator.canvas_height = 1
            animator.wraps = False
            animator.send_frame = MagicMock()
            animator.close = MagicMock()
            animators.append(animator)

        mock_create.return_value = animators
        await conductor.start(effect, lights)


async def test_add_lights_to_running_effect(conductor, light1, light2) -> None:
    """Test adding a light to a running effect registers it."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        animator1 = MagicMock()
        animator1.pixel_count = 1
        animator1.canvas_width = 1
        animator1.canvas_height = 1
        animator1.wraps = False
        animator1.send_frame = MagicMock()
        animator1.close = MagicMock()
        mock_create.return_value = [animator1]
        await conductor.start(effect, [light1])

    assert light1.serial in conductor._running
    assert light2.serial not in conductor._running

    # Add light2
    with patch.object(conductor, "_create_animators") as mock_create:
        animator2 = MagicMock()
        animator2.pixel_count = 1
        animator2.canvas_width = 1
        animator2.canvas_height = 1
        animator2.wraps = False
        animator2.send_frame = MagicMock()
        animator2.close = MagicMock()
        mock_create.return_value = [animator2]
        await conductor.add_lights(effect, [light2])

    assert light2.serial in conductor._running
    assert conductor._running[light2.serial].effect is effect

    await conductor.stop([light1, light2])


async def test_add_lights_captures_prestate(conductor, light1, light2) -> None:
    """Test that add_lights captures prestate for the new light."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.start(effect, [light1])

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.add_lights(effect, [light2])

    running = conductor._running[light2.serial]
    assert running.prestate is not None
    assert isinstance(running.prestate, PreState)

    await conductor.stop([light1, light2])


async def test_add_lights_creates_animator(conductor, light1, light2) -> None:
    """Test that add_lights creates and appends an animator."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.start(effect, [light1])

    assert len(effect._animators) == 1

    with patch.object(conductor, "_create_animators") as mock_create:
        new_animator = MagicMock(
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
            send_frame=MagicMock(),
            close=MagicMock(),
        )
        mock_create.return_value = [new_animator]
        await conductor.add_lights(effect, [light2])

    assert len(effect._animators) == 2
    assert effect._animators[1] is new_animator

    await conductor.stop([light1, light2])


async def test_add_lights_skips_already_running(conductor, light1) -> None:
    """Test that adding an already-running light is a no-op."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.start(effect, [light1])

    assert len(effect._animators) == 1

    await conductor.add_lights(effect, [light1])

    # Should still only have 1 animator — no duplicate
    assert len(effect._animators) == 1

    await conductor.stop([light1])


async def test_add_lights_filters_incompatible(conductor, light1) -> None:
    """Test that incompatible lights are not added."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.start(effect, [light1])

    # Create a non-color light
    white_light = _make_color_light("d073d5000099")
    white_light.capabilities.has_color = False

    await conductor.add_lights(effect, [white_light])

    assert white_light.serial not in conductor._running

    await conductor.stop([light1])


async def test_remove_lights_restores_state(conductor, light1, light2) -> None:
    """Test that remove_lights restores prestate."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        a1 = MagicMock(
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
            send_frame=MagicMock(),
            close=MagicMock(),
        )
        a2 = MagicMock(
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
            send_frame=MagicMock(),
            close=MagicMock(),
        )
        mock_create.return_value = [a1, a2]
        await conductor.start(effect, [light1, light2])

    # Remove light2
    with patch.object(
        conductor._state_manager, "restore_state", new_callable=AsyncMock
    ) as mock_restore:
        await conductor.remove_lights([light2])

    mock_restore.assert_called_once()
    assert light2.serial not in conductor._running

    await conductor.stop([light1])


async def test_remove_lights_closes_animator(conductor, light1, light2) -> None:
    """Test that remove_lights closes and removes the animator."""
    effect = _SimpleFrameEffect()

    a1 = MagicMock(
        pixel_count=1,
        canvas_width=1,
        canvas_height=1,
        send_frame=MagicMock(),
        close=MagicMock(),
    )
    a2 = MagicMock(
        pixel_count=1,
        canvas_width=1,
        canvas_height=1,
        send_frame=MagicMock(),
        close=MagicMock(),
    )

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [a1, a2]
        await conductor.start(effect, [light1, light2])

    assert len(effect._animators) == 2

    await conductor.remove_lights([light2])

    # Animator for light2 should have been closed
    a2.close.assert_called_once()
    assert len(effect._animators) == 1
    assert effect._animators[0] is a1

    await conductor.stop([light1])


async def test_remove_lights_no_restore(conductor, light1, light2) -> None:
    """Test remove_lights with restore_state=False skips restoration."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            ),
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            ),
        ]
        await conductor.start(effect, [light1, light2])

    with patch.object(
        conductor._state_manager, "restore_state", new_callable=AsyncMock
    ) as mock_restore:
        await conductor.remove_lights([light2], restore_state=False)

    mock_restore.assert_not_called()
    assert light2.serial not in conductor._running

    await conductor.stop([light1])


async def test_remove_last_light_cancels_task(conductor, light1) -> None:
    """Test removing the last participant cancels the background task."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.start(effect, [light1])

    task = conductor._running[light1.serial].task

    await conductor.remove_lights([light1])

    # Task should be done (cancelled)
    assert task.done()
    assert light1.serial not in conductor._running


async def test_remove_lights_keeps_other_participants(
    conductor, light1, light2
) -> None:
    """Test that removing one light doesn't affect others."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            ),
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            ),
        ]
        await conductor.start(effect, [light1, light2])

    await conductor.remove_lights([light1])

    # light2 should still be running
    assert light2.serial in conductor._running
    assert conductor._running[light2.serial].effect is effect

    # light1 should be gone
    assert light1.serial not in conductor._running

    await conductor.stop([light2])


async def test_stop_one_light_keeps_the_rest_of_the_run(
    conductor, light1, light2
) -> None:
    """Stopping one light restores it alone; the others keep running."""
    effect = _SimpleFrameEffect()
    writers = [
        MagicMock(
            pixel_count=1,
            canvas_width=1,
            canvas_height=1,
            send_frame=MagicMock(),
            close=MagicMock(),
        )
        for _ in range(2)
    ]

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = list(writers)
        await conductor.start(effect, [light1, light2])
    task = conductor._running[light2.serial].task

    await conductor.stop([light1])

    assert light1.serial not in conductor._running
    assert conductor._running[light2.serial].effect is effect
    assert not task.done()
    writers[0].close.assert_called_once()
    writers[1].close.assert_not_called()
    assert effect.participants == [light2]

    await conductor.stop([light2])

    assert task.done()
    writers[1].close.assert_called_once()
    assert conductor._running == {}


async def test_add_then_remove_roundtrip(conductor, light1, light2) -> None:
    """Test adding a light and then removing it leaves clean state."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.start(effect, [light1])

    # Add light2
    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.add_lights(effect, [light2])

    assert light2.serial in conductor._running
    assert len(effect._animators) == 2
    assert len(effect.participants) == 2

    # Remove light2
    await conductor.remove_lights([light2])

    assert light2.serial not in conductor._running
    assert len(effect._animators) == 1
    assert len(effect.participants) == 1

    await conductor.stop([light1])


# --- get_last_frame tests ---


async def test_get_last_frame_no_running_effect(conductor, light1) -> None:
    """get_last_frame returns None when no effect is running."""
    assert conductor.get_last_frame(light1) is None


async def test_get_last_frame_returns_stored_frame(conductor, light1) -> None:
    """get_last_frame returns the frame stored by the frame loop."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=4,
                canvas_width=4,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.start(effect, [light1])

    # Simulate what async_play does: store a frame in _last_frames
    frame = [HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)] * 4
    effect._last_frames[light1.serial] = frame

    result = conductor.get_last_frame(light1)
    assert result is frame
    assert len(result) == 4

    await conductor.stop([light1])


async def test_get_last_frame_returns_none_before_first_frame(
    conductor, light1
) -> None:
    """get_last_frame returns None if no frame has been generated yet."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.start(effect, [light1])

    # No frame generated yet
    assert conductor.get_last_frame(light1) is None

    await conductor.stop([light1])


async def test_get_last_frame_per_device(conductor, light1, light2) -> None:
    """get_last_frame returns the correct frame per device."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=2,
                canvas_width=2,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            ),
            MagicMock(
                pixel_count=4,
                canvas_width=4,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            ),
        ]
        await conductor.start(effect, [light1, light2])

    frame1 = [HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)] * 2
    frame2 = [HSBK(hue=120, saturation=0.5, brightness=0.5, kelvin=4000)] * 4
    effect._last_frames[light1.serial] = frame1
    effect._last_frames[light2.serial] = frame2

    result1 = conductor.get_last_frame(light1)
    result2 = conductor.get_last_frame(light2)
    assert result1 is frame1
    assert result2 is frame2
    assert len(result1) == 2
    assert len(result2) == 4

    await conductor.stop([light1, light2])


async def test_get_last_frame_after_stop_returns_none(conductor, light1) -> None:
    """get_last_frame returns None after the effect is stopped."""
    effect = _SimpleFrameEffect()

    with patch.object(conductor, "_create_animators") as mock_create:
        mock_create.return_value = [
            MagicMock(
                pixel_count=1,
                canvas_width=1,
                canvas_height=1,
                send_frame=MagicMock(),
                close=MagicMock(),
            )
        ]
        await conductor.start(effect, [light1])

    effect._last_frames[light1.serial] = [
        HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)
    ]
    assert conductor.get_last_frame(light1) is not None

    await conductor.stop([light1])

    # After stop, the running entry is removed
    assert conductor.get_last_frame(light1) is None


class _SimpleNonFrameEffect(LIFXEffect):
    """Minimal non-frame effect for testing."""

    def __init__(self) -> None:
        super().__init__(power_on=True)

    @property
    def name(self) -> str:
        return "test_non_frame"

    async def async_play(self) -> None:
        pass

    async def is_light_compatible(self, light: Light) -> bool:
        return True


async def test_get_last_frame_non_frame_effect(conductor, light1) -> None:
    """get_last_frame returns None when effect is not a FrameEffect."""
    effect = _SimpleNonFrameEffect()

    # Register a running effect manually (bypassing start to avoid real setup)
    prestate = PreState(
        power=True,
        color=HSBK(hue=0, saturation=0.0, brightness=1.0, kelvin=3500),
    )
    task = asyncio.create_task(asyncio.sleep(10))
    conductor._running[light1.serial] = RunningEffect(
        effect=effect, prestate=prestate, task=task
    )

    result = conductor.get_last_frame(light1)
    assert result is None

    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    del conductor._running[light1.serial]


async def test_add_lights_no_task_found(conductor, light1) -> None:
    """add_lights logs warning and returns when effect has no running task."""
    effect = _SimpleFrameEffect()

    # Effect is not running anywhere — no task in _running
    await conductor.add_lights(effect, [light1])

    # Light should NOT have been added
    assert light1.serial not in conductor._running


async def test_remove_lights_not_running(conductor, light1) -> None:
    """remove_lights is a no-op for lights that aren't running."""
    # light1 is not in _running
    assert light1.serial not in conductor._running

    # Should not raise — just skips the light
    await conductor.remove_lights([light1])

    assert light1.serial not in conductor._running


class _WaitingEffect(LIFXEffect):
    """Effect without frames that plays until cancelled."""

    def __init__(self) -> None:
        super().__init__(power_on=False)
        self.playing = asyncio.Event()

    @property
    def name(self) -> str:
        return "waiting"

    async def async_play(self) -> None:
        self.playing.set()
        await asyncio.Event().wait()


class _QuickEffect(LIFXEffect):
    """Effect without frames that finishes at once."""

    def __init__(self) -> None:
        super().__init__(power_on=False)

    @property
    def name(self) -> str:
        return "quick"

    async def async_play(self) -> None:
        return None


async def test_removing_a_light_before_its_effect_plays(
    conductor: Conductor, light1: MagicMock
) -> None:
    effect = _WaitingEffect()
    await conductor.start(effect, [light1])

    await conductor.remove_lights([light1], restore_state=False)

    assert conductor.effect(light1) is None
    assert not effect.playing.is_set()


async def test_removing_a_light_from_a_playing_effect_without_frames(
    conductor: Conductor, light1: MagicMock, light2: MagicMock
) -> None:
    effect = _WaitingEffect()
    await conductor.start(effect, [light1, light2])
    await effect.playing.wait()

    await conductor.remove_lights([light1], restore_state=False)

    assert effect.participants == [light2]
    assert conductor.effect(light2) is effect
    await conductor.stop([light2])


async def test_an_effect_ending_with_no_registered_participant_restores_nothing(
    conductor: Conductor, light1: MagicMock
) -> None:
    with patch.object(
        conductor._state_manager, "restore_state", AsyncMock()
    ) as restore:
        await conductor._run_effect_with_cleanup(_QuickEffect(), [light1])

    restore.assert_not_awaited()


# Each participant's brightness level while an effect runs. Frames are read as
# the effect hands them to each light's writer, and restores are read back from
# emulated lights. The clock the effects read moves only when a test moves it,
# so fades are checked at exact moments without waiting.

FULL = 1.0


class _Ramp(FrameEffect):
    """Draws pixels from dim to full brightness, recording each context."""

    def __init__(self, *, duration: float | None = None) -> None:
        super().__init__(power_on=False, fps=50.0, duration=duration)
        self.contexts: list[FrameContext] = []

    @property
    def name(self) -> str:
        return "ramp"

    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        self.contexts.append(ctx)
        return [HSBK(30, 1, b, 3500) for b in _ramp(ctx.pixel_count)]


class _Flat(_Ramp):
    """Draws every pixel at one brightness."""

    def __init__(self, brightness: float) -> None:
        super().__init__()
        self._brightness = brightness

    def generate_frame(self, ctx: FrameContext) -> list[HSBK]:
        return [HSBK(30, 1, self._brightness, 3500)] * ctx.pixel_count


class _ColorOnly(_Ramp):
    """A ramp only color lights can run."""

    def __init__(self, unfit: Light) -> None:
        super().__init__()
        self._unfit = unfit

    async def is_light_compatible(self, light: Light) -> bool:
        return light is not self._unfit


def _ramp(count: int) -> list[float]:
    return [(k + 1) / count for k in range(count)]


def _at(level: float, count: int) -> Any:
    """What a ramp looks like at a level, to within a wire unit."""
    return pytest.approx([b * level for b in _ramp(count)], abs=2e-5)


@asynccontextmanager
async def _open(*lights: Light) -> AsyncIterator[None]:
    """Connect lights, turned on, and stop whatever a test leaves running."""
    async with AsyncExitStack() as stack:
        for light in lights:
            await stack.enter_async_context(light)
            await light.stop_effect()
            await light.set_power(True)
        try:
            yield
        finally:
            for light in lights:
                await light.stop_effect()


@pytest.fixture
def bulb(emulator_devices) -> Light:
    return emulator_devices.devices[0]


@pytest.fixture
def other_bulb(emulator_devices) -> Light:
    return emulator_devices.devices[1]


@pytest.fixture
def strip(emulator_devices) -> MultiZoneLight:
    return emulator_devices.devices[4]


@pytest.fixture
def matrix(emulator_devices) -> MatrixLight:
    return emulator_devices.devices[6]


@pytest.fixture(
    params=[
        "bulb",
        "strip",
        "matrix",
        "uplight",
        "downlight",
        "mirror",
        "front",
    ]
)
def participant(request: pytest.FixtureRequest) -> Participant:
    """Every kind of participant an effect can draw on."""
    if request.param in ("uplight", "downlight"):
        return getattr(request.getfixturevalue("ceiling_device"), request.param)
    if request.param in ("mirror", "front"):
        mirror = request.getfixturevalue("mirror_device")
        return mirror.front if request.param == "front" else mirror
    return request.getfixturevalue(request.param)


def _writers(participant: Participant) -> Sequence[str | None]:
    """The light components the participant's frames go to."""
    light, component = resolve(participant)
    if component is None and hasattr(light, "front"):
        return ("front", "back")
    return (component,)


async def _shows(sent: SentFrames, participant: Participant, level: float) -> None:
    """Every pixel of the participant's next frame is at its share of a level."""
    light, _ = resolve(participant)
    for component in _writers(participant):
        frame = await sent.next(light, component)
        assert frame == _at(level, len(frame))


async def _reads(light: Light, brightness: float) -> None:
    """Wait until a light reports a brightness."""
    for _ in range(200):
        color, _, _ = await light.get_color()
        if color.brightness == pytest.approx(brightness, abs=1e-4):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{light.serial} never showed {brightness}")


def _values(colors: list[HSBK]) -> list[float]:
    return [color.brightness for color in colors]


@pytest.mark.emulator
class TestSettingALevel:
    async def test_every_kind_of_participant_follows_its_level(
        self,
        participant: Participant,
        effect_clock: EffectClock,
        sent_frames: SentFrames,
    ) -> None:
        """Pixels that differ keep their ratios before, during and after a fade."""
        light, _ = resolve(participant)
        conductor = Conductor()
        async with _open(light):
            await conductor.start(_Ramp(), [participant])
            await _shows(sent_frames, participant, FULL)

            await conductor.set_brightness(participant, 0.8)
            await _shows(sent_frames, participant, 0.8)
            assert conductor.brightness(participant) == 0.8

            # Down: half-way through a half-sine fade is half-way between
            await conductor.set_brightness(participant, 0.2, duration=4)
            await _shows(sent_frames, participant, 0.8)
            effect_clock.advance(2)
            await _shows(sent_frames, participant, 0.5)
            effect_clock.advance(2)
            await _shows(sent_frames, participant, 0.2)

            # Up: a quarter of the way in, the curve is at 14.6%
            await conductor.set_brightness(participant, 1.0, duration=4)
            effect_clock.advance(1)
            await _shows(sent_frames, participant, 0.2 + 0.8 * 0.1464466)
            effect_clock.advance(30)
            await _shows(sent_frames, participant, FULL)

            await conductor.stop([participant])

    async def test_the_last_frame_is_the_one_sent(
        self,
        participant: Participant,
        effect_clock: EffectClock,
        sent_frames: SentFrames,
    ) -> None:
        light, _ = resolve(participant)
        conductor = Conductor()
        async with _open(light):
            await conductor.start(_Ramp(), [participant], brightness=0.5)
            await _shows(sent_frames, participant, 0.5)

            frame = conductor.get_last_frame(participant)

            assert frame is not None
            rings = len(_writers(participant))
            assert (
                _values(frame) == list(_at(0.5, len(frame) // rings).expected) * rings
            )
            await conductor.stop([participant])

    async def test_one_lights_change_leaves_the_rest_of_the_run_alone(
        self, bulb, strip, effect_clock: EffectClock, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        effect = _Ramp()
        async with _open(bulb, strip):
            await conductor.start(effect, [bulb, strip])
            await _shows(sent_frames, strip, FULL)
            effect_clock.advance(7)
            await _shows(sent_frames, strip, FULL)

            await conductor.set_brightness(bulb, 0.3, duration=10)
            effect_clock.advance(5)
            await _shows(sent_frames, bulb, 0.65)
            await _shows(sent_frames, strip, FULL)

            assert conductor.brightness(strip) == 1.0
            # The effect's own clock neither restarted nor slowed
            assert effect.contexts[-1].elapsed_s == pytest.approx(12)
            assert {c.device_index for c in effect.contexts[-4:]} == {0, 1}
            await conductor.stop([bulb, strip])

    async def test_a_change_during_a_fade_does_not_jump(
        self, bulb, effect_clock: EffectClock, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        async with _open(bulb):
            await conductor.start(_Ramp(), [bulb])
            await conductor.set_brightness(bulb, 0.2, duration=4)
            effect_clock.advance(2)
            await _shows(sent_frames, bulb, 0.6)

            await conductor.set_brightness(bulb, 1.0, duration=2)
            await _shows(sent_frames, bulb, 0.6)
            effect_clock.advance(1)
            await _shows(sent_frames, bulb, 0.8)
            effect_clock.advance(1)
            await _shows(sent_frames, bulb, FULL)
            await conductor.stop([bulb])


@pytest.mark.emulator
class TestStartingAtALevel:
    async def test_one_level_covers_every_participant(
        self, bulb, other_bulb, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        async with _open(bulb, other_bulb):
            await conductor.start(_Ramp(), [bulb, other_bulb], brightness=0.4)

            await _shows(sent_frames, bulb, 0.4)
            await _shows(sent_frames, other_bulb, 0.4)
            await conductor.stop([bulb, other_bulb])

    async def test_levels_match_participants_before_any_is_left_out(
        self, bulb, other_bulb, strip, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        async with _open(bulb, other_bulb, strip):
            await conductor.start(
                _ColorOnly(unfit=other_bulb),
                [bulb, other_bulb, strip],
                brightness=[0.4, 0.6, 0.9],
            )

            await _shows(sent_frames, bulb, 0.4)
            await _shows(sent_frames, strip, 0.9)
            assert conductor.brightness(other_bulb) is None
            await conductor.stop([bulb, strip])

    async def test_added_lights_get_their_own_levels(
        self, bulb, other_bulb, strip, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        effect = _ColorOnly(unfit=other_bulb)
        async with _open(bulb, other_bulb, strip):
            await conductor.start(effect, [bulb], brightness=0.4)
            await conductor.add_lights(
                effect, [other_bulb, strip], brightness=[0.1, 0.7]
            )

            await _shows(sent_frames, strip, 0.7)
            await _shows(sent_frames, bulb, 0.4)
            await conductor.stop([bulb, strip])

    async def test_an_added_light_keeps_the_level_of_the_run_it_left(
        self, bulb, strip, effect_clock: EffectClock, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        effect = _Ramp()
        async with _open(bulb, strip):
            await conductor.start(effect, [bulb])
            await conductor.start(_Ramp(), [strip])
            await conductor.set_brightness(strip, 0.5, duration=4)
            effect_clock.advance(2)

            await conductor.add_lights(effect, [strip])

            await _shows(sent_frames, strip, 0.75)
            effect_clock.advance(2)
            await _shows(sent_frames, strip, 0.5)
            await conductor.stop([bulb, strip])


@pytest.mark.emulator
class TestRefusedCalls:
    """A rejected call leaves everything as it was."""

    @pytest.mark.parametrize("brightness", [0, -0.5, 1.1, [0.5], [0.5, 0], [0.5] * 3])
    async def test_a_bad_level_starts_nothing(
        self, bulb, strip, brightness: Any, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        running, refused = _Ramp(), _Ramp()
        async with _open(bulb, strip):
            await conductor.start(running, [bulb], brightness=0.5)

            with pytest.raises(ValueError, match="brightness"):
                await conductor.start(refused, [bulb, strip], brightness=brightness)
            with pytest.raises(ValueError, match="brightness"):
                await conductor.add_lights(
                    running, [strip, bulb], brightness=brightness
                )

            assert conductor.effect(bulb) is running
            assert conductor.effect(strip) is None
            await _shows(sent_frames, bulb, 0.5)
            await conductor.stop([bulb])

    async def test_a_bad_change_changes_nothing(
        self, bulb, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        async with _open(bulb):
            await bulb.set_color(HSBK(200, 1, 0.9, 3500))
            await conductor.start(_Ramp(), [bulb], brightness=0.5)

            for level, duration in ((0, 0), (1.5, 0), (0.3, -1)):
                with pytest.raises(ValueError):
                    await conductor.set_brightness(bulb, level, duration)

            await _shows(sent_frames, bulb, 0.5)
            await conductor.stop([bulb])
            color, _, _ = await bulb.get_color()
            assert color.brightness == pytest.approx(0.9, abs=1e-4)

    async def test_a_light_with_no_frame_effect_has_no_level(
        self, bulb, mirror_device
    ) -> None:
        conductor = Conductor()
        async with _open(bulb, mirror_device):
            assert conductor.brightness(bulb) is None
            with pytest.raises(RuntimeError, match="no effect that draws frames"):
                await conductor.set_brightness(bulb, 0.5)

            pulse = EffectPulse(period=60)
            await conductor.start(pulse, [bulb])
            assert conductor.brightness(bulb) is None
            with pytest.raises(RuntimeError, match="no effect that draws frames"):
                await conductor.set_brightness(bulb, 0.5)
            with pytest.raises(ValueError, match="brightness"):
                await conductor.start(EffectPulse(), [bulb], brightness=0.5)
            assert conductor.effect(bulb) is pulse

            # A ring of a whole-light effect is not itself a participant
            await conductor.start(_Ramp(), [mirror_device])
            assert conductor.brightness(mirror_device.front) is None
            with pytest.raises(RuntimeError, match="no effect that draws frames"):
                await conductor.set_brightness(mirror_device.front, 0.5)
            # Nor is the run another Conductor's
            with pytest.raises(RuntimeError, match="no effect that draws frames"):
                await Conductor().set_brightness(mirror_device, 0.5)
            await conductor.stop([bulb, mirror_device])


async def _paint(light: Light, brightness: Sequence[float]) -> list[HSBK]:
    """Give a strip or matrix light zones that repeat a pattern of brightness."""
    if isinstance(light, MultiZoneLight):
        count = await light.get_zone_count()
    else:
        assert isinstance(light, MatrixLight)
        count = len((await light.get_all_tile_colors())[0])
    colors = [
        HSBK(200, 0.5, brightness[k % len(brightness)] if k else brightness[0], 3500)
        for k in range(count)
    ]
    if isinstance(light, MultiZoneLight):
        await light.set_all_color_zones(colors)
    else:
        await light.set_matrix_colors(0, colors)
    return colors


async def _colors(light: Light) -> list[HSBK]:
    if isinstance(light, MultiZoneLight):
        return await light.get_all_color_zones()
    assert isinstance(light, MatrixLight)
    return (await light.get_all_tile_colors())[0]


@pytest.fixture(params=["strip", "matrix"])
def zoned(request: pytest.FixtureRequest) -> Light:
    return request.getfixturevalue(request.param)


async def _finish(conductor: Conductor, light: Light, clock: EffectClock) -> None:
    """Let an effect with a duration run out, and wait for its restore."""
    run = conductor._running[participant_key(light)]
    assert isinstance(run.effect, _Ramp)
    while not run.effect.contexts:  # its time runs from its first frame
        await asyncio.sleep(0.005)
    clock.advance(1000)
    await run.task


@pytest.mark.parametrize("completes", [False, True], ids=["stop", "completes"])
@pytest.mark.emulator
class TestRestoring:
    async def _end(
        self, conductor: Conductor, light: Light, clock: EffectClock, completes: bool
    ) -> None:
        if completes:
            await _finish(conductor, light, clock)
        else:
            await conductor.stop([light])

    @pytest.mark.parametrize("first", [0.0, 0.1])
    async def test_zones_come_back_at_the_last_level_with_their_ratios(
        self, zoned, first: float, completes: bool, effect_clock: EffectClock
    ) -> None:
        conductor = Conductor()
        async with _open(zoned):
            before = await _paint(zoned, [first, 0.8, 0.4])
            await conductor.start(_Ramp(duration=900), [zoned])
            await conductor.set_brightness(zoned, 0.9)
            await conductor.set_brightness(zoned, 0.4)

            await self._end(conductor, zoned, effect_clock, completes)

            after = await _colors(zoned)
            assert _values(after) == pytest.approx(
                [b / 2 for b in _values(before)], abs=1e-4
            )
            assert max(_values(after)) == pytest.approx(0.4, abs=1e-4)

    async def test_a_bulb_comes_back_at_the_last_level(
        self, bulb, completes: bool, effect_clock: EffectClock
    ) -> None:
        conductor = Conductor()
        async with _open(bulb):
            await bulb.set_color(HSBK(200, 1, 0.8, 3500))
            await conductor.start(_Ramp(duration=900), [bulb])
            await conductor.set_brightness(bulb, 0.3)

            await self._end(conductor, bulb, effect_clock, completes)

            color, _, _ = await bulb.get_color()
            assert color == HSBK(200, 1, 0.3, 3500)

    async def test_a_starting_level_alone_changes_no_restore(
        self, zoned, completes: bool, effect_clock: EffectClock
    ) -> None:
        conductor = Conductor()
        async with _open(zoned):
            before = await _paint(zoned, [0.1, 0.8, 0.4])
            await conductor.start(_Ramp(duration=900), [zoned], brightness=0.2)

            await self._end(conductor, zoned, effect_clock, completes)

            assert await _colors(zoned) == before

    async def test_ending_during_a_fade_restores_where_it_was_heading(
        self, zoned, completes: bool, effect_clock: EffectClock
    ) -> None:
        conductor = Conductor()
        async with _open(zoned):
            await _paint(zoned, [0.1, 0.8, 0.4])
            await conductor.start(_Ramp(duration=900), [zoned])
            await conductor.set_brightness(zoned, 0.4, duration=5000)
            effect_clock.advance(10)

            await self._end(conductor, zoned, effect_clock, completes)

            assert max(_values(await _colors(zoned))) == pytest.approx(0.4, abs=1e-4)


@pytest.mark.emulator
class TestTakingOver:
    async def test_the_next_effect_keeps_the_fade_and_the_restore(
        self, zoned, effect_clock: EffectClock, sent_frames: SentFrames
    ) -> None:
        """Across Conductors too: the light is the same participant."""
        first, second = Conductor(), Conductor()
        async with _open(zoned):
            await _paint(zoned, [0.1, 0.8, 0.4])
            await first.start(_Ramp(), [zoned])
            await first.set_brightness(zoned, 0.4, duration=4)
            effect_clock.advance(2)

            await second.start(_Ramp(), [zoned])

            await _shows(sent_frames, zoned, 0.7)
            effect_clock.advance(2)
            await _shows(sent_frames, zoned, 0.4)
            await second.stop([zoned])
            assert _values(await _colors(zoned))[:3] == pytest.approx(
                [0.05, 0.4, 0.2], abs=1e-4
            )

    async def test_a_new_starting_level_leaves_the_restore_alone(
        self, zoned, effect_clock: EffectClock, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        async with _open(zoned):
            await _paint(zoned, [0.1, 0.8, 0.4])
            await conductor.start(_Ramp(), [zoned])
            await conductor.set_brightness(zoned, 0.4, duration=4)

            await conductor.start(_Ramp(), [zoned], brightness=0.9)

            await _shows(sent_frames, zoned, 0.9)
            await conductor.stop([zoned])
            assert max(_values(await _colors(zoned))) == pytest.approx(0.4, abs=1e-4)

    async def test_an_effect_without_frames_passes_the_level_on(
        self, bulb, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        async with _open(bulb):
            await bulb.set_color(HSBK(200, 1, 0.8, 3500))
            await conductor.start(_Ramp(), [bulb])
            await conductor.set_brightness(bulb, 0.3)
            await conductor.start(EffectPulse(period=60), [bulb])
            assert conductor.brightness(bulb) is None

            await conductor.start(_Ramp(), [bulb])

            await _shows(sent_frames, bulb, 0.3)
            await conductor.stop([bulb])
            color, _, _ = await bulb.get_color()
            assert color.brightness == pytest.approx(0.3, abs=1e-4)

    async def test_a_light_that_left_its_run_starts_afresh(
        self, bulb, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        effect = _Ramp()
        async with _open(bulb):
            await conductor.start(effect, [bulb], brightness=0.3)
            await conductor.stop([bulb])
            assert conductor.brightness(bulb) is None

            await conductor.start(effect, [bulb])

            await _shows(sent_frames, bulb, FULL)
            await conductor.stop([bulb])

    async def test_a_capture_after_the_restore_is_of_the_scaled_colors(
        self, zoned
    ) -> None:
        """The settle window hands out what was restored, not the original."""
        conductor = Conductor()
        async with _open(zoned):
            await _paint(zoned, [0.1, 0.8, 0.4])
            await conductor.start(_Ramp(), [zoned])
            await conductor.set_brightness(zoned, 0.4)
            await conductor.stop([zoned])

            await conductor.start(_Ramp(), [zoned])
            await conductor.stop([zoned])

            assert max(_values(await _colors(zoned))) == pytest.approx(0.4, abs=1e-4)


@pytest.mark.emulator
class TestTheLastFrameIsTheOneSent:
    """get_last_frame() never reports a frame or level the light did not get."""

    @staticmethod
    def _gate(patch: pytest.MonkeyPatch) -> None:
        """Hold every frame back, as a light still busy with the last one does."""
        patch.setattr(
            AnimatorWriter,
            "send_frame",
            lambda *_args, **_kwargs: AnimatorStats(0, 0.0, gated=True),
        )

    async def _last(
        self, conductor: Conductor, parts: Sequence[Participant], level: float
    ) -> None:
        """Wait until every participant's last frame is at a level."""
        for _ in range(200):
            frames = [conductor.get_last_frame(part) for part in parts]
            if all(
                frame and frame[0].brightness == pytest.approx(level, abs=1e-4)
                for frame in frames
            ):
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"the last frames never reached {level}")

    @pytest.mark.parametrize("product", ["bulb", "ceiling_device"])
    async def test_a_gated_frame_is_not_reported(
        self, request, product: str, effect_clock: EffectClock
    ) -> None:
        """Nor is one a light component only staged for the gated sender."""
        light = request.getfixturevalue(product)
        parts = [light] if product == "bulb" else [light.uplight, light.downlight]
        conductor = Conductor()
        async with _open(light):
            await conductor.start(_Flat(0.6), parts)
            await self._last(conductor, parts, 0.6)
            with pytest.MonkeyPatch.context() as patch:
                self._gate(patch)
                for part in parts:
                    await conductor.set_brightness(part, 0.5)
                await asyncio.sleep(0.1)  # several frames, all held back

                for part in parts:
                    frame = conductor.get_last_frame(part)
                    assert frame is not None
                    assert frame[0].brightness == pytest.approx(0.6)

            await self._last(conductor, parts, 0.3)
            await conductor.stop(parts)

    async def test_nothing_is_reported_before_the_first_frame_is_sent(
        self, bulb, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conductor = Conductor()
        effect = _Ramp()
        async with _open(bulb):
            self._gate(monkeypatch)
            await conductor.start(effect, [bulb])
            await asyncio.sleep(0.1)

            assert effect.contexts
            assert conductor.get_last_frame(bulb) is None
            await conductor.stop([bulb])

    async def test_a_colorloop_reports_only_what_it_wrote(
        self, ceiling_device, effect_clock: EffectClock
    ) -> None:
        """The color is the moment's, as the light fades between its writes."""
        conductor = Conductor()
        parts = [ceiling_device.downlight]
        async with _open(ceiling_device):
            with pytest.MonkeyPatch.context() as patch:
                self._gate(patch)
                await conductor.start(
                    EffectColorloop(period=60, change=60, brightness=0.8), parts
                )
                await asyncio.sleep(0.15)
                assert conductor.get_last_frame(parts[0]) is None
            await asyncio.sleep(0.15)
            effect_clock.advance(9.9)
            await asyncio.sleep(0.15)
            effect_clock.advance(10)
            await self._last(conductor, parts, 0.8)

            with pytest.MonkeyPatch.context() as patch:
                self._gate(patch)
                await conductor.set_brightness(parts[0], 0.5)
                await asyncio.sleep(0.15)
                frame = conductor.get_last_frame(parts[0])
                assert frame is not None
                assert frame[0].brightness == pytest.approx(0.8)
            await asyncio.sleep(0.15)
            effect_clock.advance(0.1)

            await self._last(conductor, parts, 0.4)
            await conductor.stop(parts)

    async def _first(self, conductor: Conductor, part: Participant) -> HSBK:
        """The first color reported for a participant."""
        for _ in range(200):
            frame = conductor.get_last_frame(part)
            if frame:
                return frame[0]
            await asyncio.sleep(0.01)
        raise AssertionError("nothing was ever reported")

    async def test_a_colorloop_starts_from_its_light_components_own_color(
        self, ceiling_device, effect_clock: EffectClock
    ) -> None:
        """Not from the whole light's, which the other one may set."""
        conductor = Conductor()
        async with _open(ceiling_device):
            await ceiling_device.set_downlight_colors(HSBK(20, 1.0, 0.9, 3500))
            await ceiling_device.set_uplight_color(HSBK(200, 1.0, 0.05, 3500))
            await asyncio.sleep(0.3)
            await conductor.start(
                EffectColorloop(period=60, change=60), [ceiling_device.uplight]
            )

            first = await self._first(conductor, ceiling_device.uplight)

            assert first.hue == pytest.approx(200, abs=1)
            assert first.brightness == pytest.approx(0.05, abs=0.02)
            await conductor.stop([ceiling_device.uplight])

    async def test_a_light_joining_a_colorloop_starts_from_its_own_color(
        self, bulb, strip, ceiling_device, effect_clock: EffectClock
    ) -> None:
        conductor = Conductor()
        effect = EffectColorloop(period=60, change=60)
        async with _open(bulb, strip, ceiling_device):
            await bulb.set_color(HSBK(20, 1.0, 0.9, 3500))
            await strip.set_color(HSBK(200, 1.0, 0.05, 3500))
            await ceiling_device.set_uplight_color(HSBK(250, 1.0, 0.05, 3500))
            await asyncio.sleep(0.3)
            await conductor.start(effect, [bulb])
            joining = [strip, ceiling_device.uplight]
            await conductor.add_lights(effect, joining)

            for part, hue in zip(joining, (200, 250)):
                first = await self._first(conductor, part)
                assert first.hue == pytest.approx(hue, abs=1)
                assert first.brightness == pytest.approx(0.05, abs=0.02)
            await conductor.stop([bulb, *joining])

    async def test_a_light_that_rejoins_reports_nothing_from_before(
        self, bulb, other_bulb
    ) -> None:
        conductor = Conductor()
        effect = _Flat(0.6)
        async with _open(bulb, other_bulb):
            await conductor.start(effect, [bulb, other_bulb])
            await self._last(conductor, [bulb], 0.6)
            await conductor.remove_lights([bulb])
            with pytest.MonkeyPatch.context() as patch:
                self._gate(patch)
                await conductor.add_lights(effect, [bulb])
                await asyncio.sleep(0.05)

                assert conductor.get_last_frame(bulb) is None
            await conductor.stop([bulb, other_bulb])


class _Writes:
    """The color writes colorloop makes to a bulb, as (brightness, duration)."""

    def __init__(self, light: Light, monkeypatch: pytest.MonkeyPatch) -> None:
        self.made: list[tuple[float, float]] = []
        set_color = light.set_color

        async def record(color: HSBK, duration: float = 0.0) -> None:
            self.made.append((color.brightness, duration))
            await set_color(color, duration=duration)

        monkeypatch.setattr(light, "set_color", record)

    async def after(self, count: int) -> None:
        for _ in range(400):
            if len(self.made) >= count:
                return
            await asyncio.sleep(0.005)
        raise AssertionError(f"only {len(self.made)} of {count} writes were made")


@pytest.mark.emulator
class TestColorloopLevels:
    """Colorloop writes once per step, so a level needs writes of its own."""

    async def test_a_bulb_follows_its_level_between_steps(
        self, bulb, effect_clock: EffectClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conductor = Conductor()
        async with _open(bulb):
            await bulb.set_color(HSBK(200, 1, 0.8, 3500))
            writes = _Writes(bulb, monkeypatch)
            # Steps of 10 seconds
            effect = EffectColorloop(period=60, change=60)
            await conductor.start(effect, [bulb])
            await writes.after(1)
            effect_clock.advance(2)

            await conductor.set_brightness(bulb, 0.5, duration=4)
            await writes.after(2)
            await asyncio.sleep(0.2)  # several frames, and no more writes
            assert writes.made == [(0.8, 10), (pytest.approx(0.4), 4)]

            effect_clock.advance(4)
            await writes.after(3)
            assert writes.made[2] == (pytest.approx(0.4), 4)

            await conductor.stop([bulb])
            color, _, _ = await bulb.get_color()
            assert color.brightness == pytest.approx(0.5, abs=1e-4)

    async def test_a_second_colorloop_does_not_dim_the_light_again(
        self, bulb, effect_clock: EffectClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conductor = Conductor()
        async with _open(bulb):
            await bulb.set_color(HSBK(200, 1, 0.8, 3500))
            await conductor.start(_Ramp(), [bulb])
            await conductor.set_brightness(bulb, 0.5)

            await _reads(bulb, 0.5)
            effect_clock.advance(1)
            writes = _Writes(bulb, monkeypatch)

            await conductor.start(EffectColorloop(period=60, change=60), [bulb])
            await writes.after(1)

            # The ramp drew full brightness, shown at a level of 0.5
            assert writes.made[0][0] == pytest.approx(0.5, abs=1e-3)
            await conductor.stop([bulb])

    @pytest.mark.parametrize("taken_over", [False, True])
    async def test_a_change_before_the_first_write_shows_at_once(
        self,
        bulb,
        taken_over: bool,
        effect_clock: EffectClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One short write applies it, then another carries on with the step."""
        conductor = Conductor()
        async with _open(bulb):
            await bulb.set_color(HSBK(200, 1, 0.8, 3500))
            writes = _Writes(bulb, monkeypatch)
            # Nothing yields to the frame loop before the change is made
            await conductor.start(EffectColorloop(period=60, change=60), [bulb])
            await conductor.set_brightness(bulb, 0.5)
            if taken_over:
                await conductor.start(EffectColorloop(period=60, change=60), [bulb])
            await writes.after(1)
            effect_clock.advance(0.1)
            await writes.after(2)

            assert writes.made == [
                (pytest.approx(0.4), pytest.approx(0.05)),
                (pytest.approx(0.4), pytest.approx(9.9)),
            ]
            await conductor.stop([bulb])

    async def test_a_starting_level_is_reached_over_the_first_step(
        self, bulb, effect_clock: EffectClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conductor = Conductor()
        async with _open(bulb):
            await bulb.set_color(HSBK(200, 1, 0.8, 3500))
            writes = _Writes(bulb, monkeypatch)

            await conductor.start(
                EffectColorloop(period=60, change=60), [bulb], brightness=0.5
            )
            await writes.after(1)

            assert writes.made == [(pytest.approx(0.4), 10)]
            await conductor.stop([bulb])

    @pytest.mark.parametrize("pulse_between", [False, True])
    async def test_a_level_the_light_never_showed_is_not_undone(
        self,
        bulb,
        pulse_between: bool,
        effect_clock: EffectClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A change made between frames has not reached the light yet."""
        conductor = Conductor()
        async with _open(bulb):
            await bulb.set_color(HSBK(200, 1, 0.1, 3500))
            await conductor.start(_Flat(0.6), [bulb])
            await _reads(bulb, 0.6)
            effect_clock.advance(1)
            # Hold the old effect between frames
            monkeypatch.setattr(
                AnimatorWriter,
                "send_frame",
                lambda *_args, **_kwargs: AnimatorStats(0, 0.0, gated=True),
            )
            await conductor.set_brightness(bulb, 0.5)
            await asyncio.sleep(0.1)
            if pulse_between:
                await conductor.start(
                    EffectPulse(period=60, color=HSBK(0, 0, 0.6, 3500)), [bulb]
                )
            writes = _Writes(bulb, monkeypatch)

            await conductor.start(EffectColorloop(period=60, change=60), [bulb])
            await writes.after(1)

            # The light still showed the drawn 0.6, so it is dimmed just once
            assert writes.made[0][0] == pytest.approx(0.3, abs=1e-3)
            await conductor.stop([bulb])

    async def test_a_colorloop_taken_over_before_its_write_is_read_as_it_shows(
        self, bulb, effect_clock: EffectClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Colorloop's level reaches the light with its next write, not before."""
        conductor = Conductor()
        async with _open(bulb):
            await bulb.set_color(HSBK(200, 1, 0.6, 3500))
            writes = _Writes(bulb, monkeypatch)
            await conductor.start(EffectColorloop(period=60, change=60), [bulb])
            await writes.after(1)
            effect_clock.advance(2)

            # Nothing yields to the frame loop between these two
            await conductor.set_brightness(bulb, 0.5)
            await conductor.start(EffectColorloop(period=60, change=60), [bulb])
            await writes.after(2)

            assert writes.made[1][0] == pytest.approx(0.3, abs=1e-3)
            await conductor.stop([bulb])

    async def test_a_component_follows_its_level_between_steps(
        self, ceiling_device, effect_clock: EffectClock, sent_frames: SentFrames
    ) -> None:
        conductor = Conductor()
        downlight = ceiling_device.downlight
        async with _open(ceiling_device):
            effect = EffectColorloop(period=60, change=60, brightness=0.8)
            await conductor.start(effect, [downlight])

            async def shows(level: float) -> None:
                for _ in range(300):
                    tile = (await ceiling_device.get_all_tile_colors())[0]
                    # A cell with an LED: the corners of this Ceiling have none
                    if tile[27].brightness == pytest.approx(level, abs=1e-3):
                        return
                    await asyncio.sleep(0.01)
                raise AssertionError(f"the downlight never showed {level}")

            # Past the first step, which fades up from the light's own color
            await sent_frames.next(ceiling_device, "downlight")
            effect_clock.advance(10)
            await asyncio.sleep(0.15)
            effect_clock.advance(2)
            await conductor.set_brightness(downlight, 0.5)

            await shows(0.4)
            assert conductor.brightness(downlight) == 0.5
            await conductor.stop([downlight])
