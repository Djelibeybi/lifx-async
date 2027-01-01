"""Tests for DeviceStateManager."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from lifx.color import HSBK
from lifx.devices.component.effect_support import component_positions
from lifx.devices.component.light import ComponentMatrixLight
from lifx.devices.component.participant import ComponentName
from lifx.devices.light import Light
from lifx.devices.matrix import MatrixLight
from lifx.devices.multizone import MultiZoneLight
from lifx.devices.paint_record import PaintRecord
from lifx.effects.models import PreState
from lifx.effects.state_manager import DeviceStateManager, prestate_at
from lifx.exceptions import LifxTimeoutError
from lifx.protocol.protocol_types import MultiZoneApplicationRequest
from tests.test_devices.test_component_transitions import build_rig


@pytest.fixture
def state_manager() -> DeviceStateManager:
    """Create a DeviceStateManager instance."""
    return DeviceStateManager()


@pytest.fixture
def mock_light() -> MagicMock:
    """Create a mock light device."""
    light = MagicMock()
    light.serial = "d073d5123456"
    light._await_paint_settled = AsyncMock()
    light._clamp_color.side_effect = lambda color: color
    light._clamp_colors.side_effect = lambda colors: colors
    return light


@pytest.fixture
def mock_multizone_light() -> MagicMock:
    """Create a mock multizone light device."""
    light = MagicMock(spec=MultiZoneLight)
    light.serial = "d073d5abcdef"
    light._clamp_colors.side_effect = lambda colors: colors
    light.capabilities = MagicMock()
    return light


def test_state_manager_initialization(state_manager) -> None:
    """Test DeviceStateManager initialization."""
    assert isinstance(state_manager, DeviceStateManager)


def test_state_manager_repr(state_manager) -> None:
    """Test DeviceStateManager string representation."""
    assert repr(state_manager) == "DeviceStateManager()"


@pytest.mark.asyncio
async def test_capture_state_regular_light(state_manager, mock_light) -> None:
    """Test capturing state from a regular light."""
    # Setup mock responses
    mock_light.get_power = AsyncMock(return_value=True)
    color = HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=3500)
    mock_light.get_color = AsyncMock(return_value=(color, 100, 200))

    # Capture state
    prestate = await state_manager.capture_state(mock_light)

    # Verify captured state
    assert isinstance(prestate, PreState)
    assert prestate.power is True
    assert prestate.color == color
    assert prestate.zone_colors is None  # Not a multizone device


@pytest.mark.asyncio
async def test_capture_state_powered_off_light(state_manager, mock_light) -> None:
    """Test capturing state from a powered off light."""
    # Setup mock responses for powered off light
    mock_light.get_power = AsyncMock(return_value=0)
    color = HSBK(hue=0, saturation=0, brightness=0, kelvin=3500)
    mock_light.get_color = AsyncMock(return_value=(color, 0, 200))

    # Capture state
    prestate = await state_manager.capture_state(mock_light)

    # Verify captured state
    assert prestate.power is False
    assert prestate.color.brightness == 0


@pytest.mark.asyncio
async def test_capture_state_multizone_extended(
    state_manager, mock_multizone_light
) -> None:
    """Test capturing state from multizone light with extended support."""
    # Setup mock responses
    mock_multizone_light.get_power = AsyncMock(return_value=True)
    color = HSBK(hue=180, saturation=0.8, brightness=0.7, kelvin=4000)
    mock_multizone_light.get_color = AsyncMock(return_value=(color, 100, 200))

    # Setup extended multizone
    mock_multizone_light.capabilities.has_extended_multizone = True
    mock_multizone_light.get_zone_count = AsyncMock(return_value=16)
    zone_colors = [
        HSBK(hue=i * 20, saturation=1.0, brightness=0.8, kelvin=3500) for i in range(16)
    ]
    mock_multizone_light.get_extended_color_zones = AsyncMock(return_value=zone_colors)

    # Capture state
    prestate = await state_manager.capture_state(mock_multizone_light)

    # Verify captured state
    assert prestate.power is True
    assert prestate.color == color
    assert prestate.zone_colors == zone_colors
    assert len(prestate.zone_colors) == 16
    mock_multizone_light.get_extended_color_zones.assert_called_once_with(
        start=0, end=15
    )


@pytest.mark.asyncio
async def test_capture_state_multizone_standard(
    state_manager, mock_multizone_light
) -> None:
    """Test capturing state from multizone light without extended support."""
    # Setup mock responses
    mock_multizone_light.get_power = AsyncMock(return_value=True)
    color = HSBK(hue=240, saturation=0.9, brightness=0.6, kelvin=2700)
    mock_multizone_light.get_color = AsyncMock(return_value=(color, 100, 200))

    # Setup standard multizone
    mock_multizone_light.capabilities.has_extended_multizone = False
    mock_multizone_light.get_zone_count = AsyncMock(return_value=8)
    zone_colors = [
        HSBK(hue=i * 45, saturation=1.0, brightness=0.8, kelvin=3500) for i in range(8)
    ]
    mock_multizone_light.get_color_zones = AsyncMock(return_value=zone_colors)

    # Capture state
    prestate = await state_manager.capture_state(mock_multizone_light)

    # Verify captured state
    assert prestate.zone_colors == zone_colors
    assert len(prestate.zone_colors) == 8
    mock_multizone_light.get_color_zones.assert_called_once_with(start=0, end=7)


@pytest.mark.asyncio
async def test_capture_state_multizone_failure(
    state_manager, mock_multizone_light
) -> None:
    """Test capturing state when zone capture fails."""
    # Setup mock responses
    mock_multizone_light.get_power = AsyncMock(return_value=True)
    color = HSBK(hue=300, saturation=0.7, brightness=0.5, kelvin=3000)
    mock_multizone_light.get_color = AsyncMock(return_value=(color, 100, 200))

    # Setup zone capture to fail
    mock_multizone_light.capabilities.has_extended_multizone = True
    mock_multizone_light.get_zone_count = AsyncMock(
        side_effect=Exception("Network error")
    )

    # Capture state should handle exception gracefully
    prestate = await state_manager.capture_state(mock_multizone_light)

    # Verify captured state (zones should be None)
    assert prestate.power is True
    assert prestate.color == color
    assert prestate.zone_colors is None


@pytest.mark.asyncio
async def test_restore_state_regular_light(state_manager, mock_light) -> None:
    """Test restoring state to a regular light."""
    # Setup mock methods
    mock_light.set_color = AsyncMock()
    mock_light.set_power = AsyncMock()

    # Create prestate
    color = HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=3500)
    prestate = PreState(power=True, color=color, zone_colors=None)

    # Restore state
    await state_manager.restore_state(mock_light, prestate)

    # Verify restoration
    mock_light.set_color.assert_called_once_with(color, duration=0.0)
    mock_light.set_power.assert_called_once_with(True, duration=0.0)


@pytest.mark.asyncio
async def test_restore_state_powered_off_light(state_manager, mock_light) -> None:
    """Test restoring powered off state."""
    # Setup mock methods
    mock_light.set_color = AsyncMock()
    mock_light.set_power = AsyncMock()

    mock_light.get_power = AsyncMock(return_value=0)

    # Create powered-off prestate
    color = HSBK(hue=0, saturation=0, brightness=0, kelvin=3500)
    prestate = PreState(power=False, color=color, zone_colors=None)

    # Restore state
    await state_manager.restore_state(mock_light, prestate)

    # Verify power restored to off
    mock_light.set_power.assert_called_once_with(False, duration=0.0)


@pytest.mark.asyncio
async def test_restore_to_off_turns_off_before_writing_colours(
    state_manager, mock_light
) -> None:
    """A light that was off goes dark first, then gets its colours back.

    Writing colours while the light is still on shows them as a flash, and
    real firmware keeps reporting power on for a moment after an
    acknowledged power-off, so the colours wait until it reports off.
    """
    order = MagicMock()
    mock_light.set_power = AsyncMock()
    mock_light.get_power = AsyncMock(side_effect=[65535, 65535, 0])
    mock_light.set_color = AsyncMock()
    order.attach_mock(mock_light.set_power, "set_power")
    order.attach_mock(mock_light.get_power, "get_power")
    order.attach_mock(mock_light.set_color, "set_color")
    color = HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=3500)

    await state_manager.restore_state(mock_light, PreState(power=False, color=color))

    names = [c[0] for c in order.mock_calls]
    assert names == ["set_power", "get_power", "get_power", "get_power", "set_color"]
    mock_light.set_power.assert_called_once_with(False, duration=0.0)
    mock_light.set_color.assert_called_once_with(color, duration=0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", [True, False])
async def test_restore_state_multizone_delegates_to_set_all_color_zones(
    state_manager, mock_multizone_light, extended: bool
) -> None:
    """Test the restore hands the whole list to set_all_color_zones.

    Choosing the packet type and chunking past the 82-color extended limit is
    set_all_color_zones' job, so the restore no longer branches on
    capabilities itself.
    """
    mock_multizone_light.set_all_color_zones = AsyncMock()
    mock_multizone_light.set_color = AsyncMock()
    mock_multizone_light.set_power = AsyncMock()
    mock_multizone_light.capabilities.has_extended_multizone = extended

    color = HSBK(hue=180, saturation=0.8, brightness=0.7, kelvin=4000)
    zone_colors = [
        HSBK(hue=i * 20, saturation=1.0, brightness=0.8, kelvin=3500) for i in range(16)
    ]
    prestate = PreState(power=True, color=color, zone_colors=zone_colors)

    await state_manager.restore_state(mock_multizone_light, prestate)

    mock_multizone_light.set_all_color_zones.assert_awaited_once_with(
        zone_colors,
        duration=0.0,
        apply=MultiZoneApplicationRequest.APPLY,
    )


async def test_restore_state_multizone_chunks_past_the_extended_limit(
    state_manager,
) -> None:
    """Test a strip longer than 82 zones restores instead of raising.

    The old restore called set_extended_color_zones with every captured zone,
    which raised ValueError past 82 colors — swallowed by the broad handler,
    so the strip silently stayed on the effect's last frame.
    """
    light = MultiZoneLight(serial="d073d5abcdef", ip="192.168.1.100")
    light._capabilities = MagicMock()
    light._capabilities.has_extended_multizone = True
    light._capabilities.temperature_range = None
    light._zone_count = 128
    light.set_extended_color_zones = AsyncMock()
    light.set_color = AsyncMock()
    light.set_power = AsyncMock()

    color = HSBK(hue=180, saturation=0.8, brightness=0.7, kelvin=4000)
    zone_colors = [
        HSBK(hue=i * 2, saturation=1.0, brightness=0.8, kelvin=3500) for i in range(128)
    ]
    prestate = PreState(power=True, color=color, zone_colors=zone_colors)

    await state_manager.restore_state(light, prestate)

    assert light.set_extended_color_zones.await_count == 2
    assert [
        call.args[0] for call in light.set_extended_color_zones.await_args_list
    ] == [
        0,
        82,
    ]


@pytest.mark.asyncio
async def test_restore_color_failure_handling(state_manager, mock_light) -> None:
    """Test restore handles color setting failures gracefully."""
    # Setup mock to fail
    mock_light.set_color = AsyncMock(side_effect=Exception("Network error"))
    mock_light.set_power = AsyncMock()

    # Create prestate
    color = HSBK(hue=60, saturation=0.5, brightness=0.4, kelvin=3200)
    prestate = PreState(power=True, color=color, zone_colors=None)

    # Restore should not raise exception
    await state_manager.restore_state(mock_light, prestate)

    # Power should still be restored despite color failure
    mock_light.set_power.assert_called_once()


@pytest.mark.asyncio
async def test_restore_power_failure_handling(state_manager, mock_light) -> None:
    """Test restore handles power setting failures gracefully."""
    # Setup mock to fail on power
    mock_light.set_color = AsyncMock()
    mock_light.set_power = AsyncMock(side_effect=Exception("Device offline"))

    # Create prestate
    color = HSBK(hue=90, saturation=0.7, brightness=0.9, kelvin=5000)
    prestate = PreState(power=True, color=color, zone_colors=None)

    # Restore should not raise exception
    await state_manager.restore_state(mock_light, prestate)

    # Color should have been restored before power failure
    mock_light.set_color.assert_called_once()


@pytest.mark.asyncio
async def test_restore_zones_failure_handling(
    state_manager, mock_multizone_light
) -> None:
    """Test restore handles zone setting failures gracefully."""
    # Setup mock to fail on zones
    mock_multizone_light.set_all_color_zones = AsyncMock(
        side_effect=Exception("Zone error")
    )
    mock_multizone_light.set_color = AsyncMock()
    mock_multizone_light.set_power = AsyncMock()
    mock_multizone_light.capabilities.has_extended_multizone = True

    # Create multizone prestate
    color = HSBK(hue=210, saturation=0.6, brightness=0.5, kelvin=3800)
    zone_colors = [
        HSBK(hue=i * 30, saturation=1.0, brightness=0.8, kelvin=3500) for i in range(8)
    ]
    prestate = PreState(power=True, color=color, zone_colors=zone_colors)

    # Restore should not raise exception
    await state_manager.restore_state(mock_multizone_light, prestate)

    # Color and power should still be restored despite zone failure
    mock_multizone_light.set_color.assert_called_once()
    mock_multizone_light.set_power.assert_called_once()


@pytest.mark.parametrize(
    "get_power",
    [
        AsyncMock(return_value=65535),
        AsyncMock(side_effect=LifxTimeoutError("no reply")),
    ],
    ids=["never-reports-off", "power-read-fails"],
)
@pytest.mark.asyncio
async def test_restore_to_off_writes_no_colours_unless_off_is_confirmed(
    state_manager, mock_light, caplog, monkeypatch, get_power
) -> None:
    """Colours written to a light that may still be lit would flash.

    When the light never reports off, or its power cannot be read, the
    colours are left alone and the restore says so.
    """
    monkeypatch.setattr("lifx.devices.light.POWER_OFF_WAIT_SECONDS", 0.05)
    mock_light.set_power = AsyncMock()
    mock_light.get_power = get_power
    mock_light.set_color = AsyncMock()
    color = HSBK(hue=120, saturation=1.0, brightness=0.8, kelvin=3500)

    await state_manager.restore_state(mock_light, PreState(power=False, color=color))

    mock_light.set_power.assert_called_once_with(False, duration=0.0)
    mock_light.set_color.assert_not_called()
    assert "_wait_until_off" in caplog.text


async def test_restore_state_multizone_keeps_its_zones(state_manager) -> None:
    """Restoring a strip writes its zones and never one colour over them.

    SetColor paints every zone, so a single-colour write after the zones
    would flatten the strip back to one colour.
    """
    light = MultiZoneLight(serial="d073d5abcdef", ip="192.168.1.100")
    light._capabilities = MagicMock()
    light._capabilities.has_extended_multizone = True
    light._capabilities.temperature_range = None
    light._zone_count = 4
    zone_colors = [
        HSBK(hue=i * 90, saturation=1.0, brightness=0.8, kelvin=3500) for i in range(4)
    ]
    shown: list[HSBK] = []

    async def set_zones(_index: int, colors: list[HSBK], **_kwargs: object) -> None:
        shown[:] = list(colors)

    async def set_color(color: HSBK, **_kwargs: object) -> None:
        shown[:] = [color] * 4

    light.set_extended_color_zones = AsyncMock(side_effect=set_zones)
    light.set_color = AsyncMock(side_effect=set_color)
    light.set_power = AsyncMock()

    prestate = PreState(power=True, color=zone_colors[0], zone_colors=zone_colors)
    await state_manager.restore_state(light, prestate)

    assert shown == zone_colors
    light.set_color.assert_not_awaited()


class _FakeClock:
    """A clock the test advances by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _color_light(serial: str = "d073d5000099") -> MagicMock:
    light = MagicMock()
    light.serial = serial
    light._await_paint_settled = AsyncMock()
    light.set_color = AsyncMock()
    light.set_power = AsyncMock()
    # Captured off, so a restore turns the light off and asks until it
    # reports off before writing its color back.
    light.get_power = AsyncMock(return_value=0)
    light._state_writes = 0
    light.get_color = AsyncMock(
        return_value=(HSBK(hue=10, saturation=1.0, brightness=0.5, kelvin=3500), 0, "")
    )
    return light


class TestSettleWindow:
    """A capture soon after a restore returns what was restored."""

    async def test_capture_inside_the_window_returns_the_restored_prestate(
        self,
    ) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _color_light()
        first = await manager.capture_state(light)
        await manager.restore_state(light, first)
        light.get_color.reset_mock()
        # The device is mid-fade and would report something else.
        light.get_color.return_value = (
            HSBK(hue=200, saturation=1.0, brightness=1.0, kelvin=3500),
            65535,
            "",
        )

        clock.now += 4.9
        second = await manager.capture_state(light)

        assert second == first
        light.get_color.assert_not_called()

    async def test_capture_past_the_window_reads_the_device(self) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _color_light()
        first = await manager.capture_state(light)
        await manager.restore_state(light, first)
        light.get_color.reset_mock()

        clock.now += 5.0
        await manager.capture_state(light)

        light.get_color.assert_awaited_once()

    async def test_a_fresh_read_ends_the_window(self) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _color_light()
        await manager.restore_state(light, await manager.capture_state(light))
        clock.now += 6.0
        await manager.capture_state(light)
        light.get_color.reset_mock()

        await manager.capture_state(light)

        light.get_color.assert_awaited_once()

    async def test_a_light_that_was_not_restored_is_read(self) -> None:
        manager = DeviceStateManager(clock=_FakeClock())
        restored = _color_light("d073d5000001")
        other = _color_light("d073d5000002")
        await manager.restore_state(restored, await manager.capture_state(restored))

        await manager.capture_state(other)

        other.get_color.assert_awaited_once()

    async def test_zero_disables_the_window(self) -> None:
        manager = DeviceStateManager(settle_window=0, clock=_FakeClock())
        light = _color_light()
        await manager.restore_state(light, await manager.capture_state(light))
        light.get_color.reset_mock()

        await manager.capture_state(light)

        light.get_color.assert_awaited_once()

    async def test_the_window_is_configurable(self) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(settle_window=1.0, clock=clock)
        assert manager.settle_window == 1.0
        light = _color_light()
        await manager.restore_state(light, await manager.capture_state(light))
        light.get_color.reset_mock()

        clock.now += 0.9
        await manager.capture_state(light)
        light.get_color.assert_not_called()

        clock.now += 0.2
        await manager.capture_state(light)
        light.get_color.assert_awaited_once()

    def test_a_negative_window_is_refused(self) -> None:
        with pytest.raises(ValueError):
            DeviceStateManager(settle_window=-1)

    async def test_a_caller_write_after_the_restore_ends_the_window(self) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _color_light()
        await manager.restore_state(light, await manager.capture_state(light))
        light.get_color.reset_mock()

        light._state_writes += 1
        clock.now += 1.0
        await manager.capture_state(light)

        light.get_color.assert_awaited_once()


def _zoned_light(serial: str = "d073d5000098") -> MagicMock:
    light = MagicMock(spec=MultiZoneLight)
    light.serial = serial
    light._clamp_color.side_effect = lambda color: color
    light._clamp_colors.side_effect = lambda colors: colors
    light.capabilities = MagicMock(has_extended_multizone=True)
    light._state_writes = 0
    light._paint_record = None
    light.set_color = AsyncMock()
    light.set_power = AsyncMock()
    light.set_all_color_zones = AsyncMock()
    light.get_power = AsyncMock(return_value=65535)
    light.get_color = AsyncMock(
        return_value=(
            HSBK(hue=10, saturation=1.0, brightness=0.5, kelvin=3500),
            65535,
            "",
        )
    )
    light.get_zone_count = AsyncMock(return_value=2)
    light.get_extended_color_zones = AsyncMock(
        return_value=[
            HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500),
            HSBK(hue=120, saturation=1.0, brightness=1.0, kelvin=3500),
        ]
    )
    return light


def _tiled_light(serial: str = "d073d5000097") -> MagicMock:
    light = MagicMock(spec=MatrixLight)
    light.serial = serial
    light._clamp_color.side_effect = lambda color: color
    light._clamp_colors.side_effect = lambda colors: colors
    light._state_writes = 0
    light._paint_record = None
    light.set_color = AsyncMock()
    light.set_power = AsyncMock()
    light.set_matrix_colors = AsyncMock()
    light.get_power = AsyncMock(return_value=65535)
    light.get_color = AsyncMock(
        return_value=(
            HSBK(hue=10, saturation=1.0, brightness=0.5, kelvin=3500),
            65535,
            "",
        )
    )
    light.get_all_tile_colors = AsyncMock(
        return_value=[[HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)] * 4]
    )
    return light


class TestSettleWindowNeedsACompleteRestore:
    """Only a restore that put the light back opens the settle window."""

    async def test_a_failed_color_write_leaves_the_next_capture_reading(
        self,
    ) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _color_light()
        first = await manager.capture_state(light)
        light.set_color.side_effect = LifxTimeoutError("no reply")
        await manager.restore_state(light, first)
        light.get_color.reset_mock()

        clock.now += 1.0
        await manager.capture_state(light)

        light.get_color.assert_awaited_once()

    async def test_a_failed_power_write_leaves_the_next_capture_reading(
        self,
    ) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _color_light()
        light.get_color.return_value = (
            HSBK(hue=10, saturation=1.0, brightness=0.5, kelvin=3500),
            65535,
            "",
        )
        first = await manager.capture_state(light)
        light.set_power.side_effect = LifxTimeoutError("no reply")
        await manager.restore_state(light, first)
        light.get_color.reset_mock()

        clock.now += 1.0
        await manager.capture_state(light)

        light.get_color.assert_awaited_once()

    async def test_a_zone_fallback_to_one_color_leaves_the_next_capture_reading(
        self,
    ) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _zoned_light()
        first = await manager.capture_state(light)
        light.set_all_color_zones.side_effect = LifxTimeoutError("no reply")
        await manager.restore_state(light, first)
        light.set_color.assert_awaited_once()
        light.get_color.reset_mock()

        clock.now += 1.0
        await manager.capture_state(light)

        light.get_color.assert_awaited_once()

    async def test_a_restored_strip_opens_the_window(self) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _zoned_light()
        first = await manager.capture_state(light)
        await manager.restore_state(light, first)
        light.get_color.reset_mock()

        clock.now += 1.0
        second = await manager.capture_state(light)

        assert second == first
        light.get_color.assert_not_called()

    async def test_a_failed_tile_write_leaves_the_next_capture_reading(
        self,
    ) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _tiled_light()
        first = await manager.capture_state(light)
        light.set_matrix_colors.side_effect = LifxTimeoutError("no reply")
        await manager.restore_state(light, first)
        light.get_color.reset_mock()

        clock.now += 1.0
        await manager.capture_state(light)

        light.get_color.assert_awaited_once()

    async def test_a_restored_matrix_opens_the_window(self) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _tiled_light()
        first = await manager.capture_state(light)
        await manager.restore_state(light, first)
        light.get_color.reset_mock()

        clock.now += 1.0
        second = await manager.capture_state(light)

        assert second == first
        light.get_color.assert_not_called()

    async def test_skipped_colors_after_a_power_off_leave_the_next_capture_reading(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr("lifx.devices.light.POWER_OFF_WAIT_SECONDS", 0.05)
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _color_light()
        light.get_power = AsyncMock(return_value=65535)  # never reports off
        first = await manager.capture_state(light)
        assert first.power is False
        await manager.restore_state(light, first)
        light.set_color.assert_not_called()
        light.get_color.reset_mock()

        clock.now += 1.0
        await manager.capture_state(light)

        light.get_color.assert_awaited_once()

    async def test_an_incomplete_restore_ends_an_earlier_window(self) -> None:
        clock = _FakeClock()
        manager = DeviceStateManager(clock=clock)
        light = _color_light()
        first = await manager.capture_state(light)
        await manager.restore_state(light, first)
        clock.now += 1.0
        light.set_color.side_effect = LifxTimeoutError("no reply")
        await manager.restore_state(light, first)
        light.get_color.reset_mock()

        clock.now += 1.0
        await manager.capture_state(light)

        light.get_color.assert_awaited_once()


def _shades(*brightness: float) -> list[HSBK]:
    return [HSBK(200, 0.5, b, 3500) for b in brightness]


def _brightness(colors: list[HSBK] | None) -> list[float]:
    assert colors is not None
    return [color.brightness for color in colors]


def _strip() -> MultiZoneLight:
    return MultiZoneLight(serial="d073d5000096", ip="192.0.2.1")


class TestPrestateAt:
    """The state a restore puts back once a level was set during the run."""

    def test_no_level_set_leaves_the_state_alone(self) -> None:
        prestate = PreState(power=True, color=_shades(0.8)[0])

        assert prestate_at(_strip(), None, prestate, None) is prestate

    def test_a_bulb_comes_back_at_the_level(self) -> None:
        prestate = PreState(power=True, color=HSBK(120, 0.7, 0.8, 2700))

        scaled = prestate_at(
            Light(serial="d073d5000095", ip="192.0.2.1"), None, prestate, 0.3
        )

        assert scaled.color == HSBK(120, 0.7, 0.3, 2700)
        assert scaled.power is True
        assert prestate.color.brightness == 0.8

    @pytest.mark.parametrize("first", [0.0, 0.1])
    def test_a_strip_scales_by_its_brightest_zone(self, first: float) -> None:
        """GetColor reports only zone 0, which may be dim or off."""
        zones = _shades(first, 0.8, 0.4)
        prestate = PreState(power=True, color=zones[0], zone_colors=zones)

        scaled = prestate_at(_strip(), None, prestate, 0.4)

        assert _brightness(scaled.zone_colors) == pytest.approx([first / 2, 0.4, 0.2])

    @pytest.mark.parametrize("first", [0.0, 0.1])
    def test_a_matrix_light_scales_by_its_brightest_pixel(self, first: float) -> None:
        light = MatrixLight(serial="d073d5000094", ip="192.0.2.1")
        light._device_chain = [MagicMock(width=2, height=1)] * 2
        # The cell past each tile's own two is padding, which is never shown
        tiles = [_shades(first, 0.2, 1.0), _shades(0.5, 0.25, 1.0)]
        prestate = PreState(power=True, color=tiles[0][0], tile_colors=tiles)

        scaled = prestate_at(light, None, prestate, 1.0)

        assert scaled.tile_colors is not None
        assert _brightness(scaled.tile_colors[0]) == pytest.approx([first * 2, 0.4, 1])
        assert _brightness(scaled.tile_colors[1]) == pytest.approx([1.0, 0.5, 1])

    def test_a_dark_light_is_left_as_captured(self) -> None:
        zones = _shades(0.0, 0.0)
        prestate = PreState(power=True, color=zones[0], zone_colors=zones)

        scaled = prestate_at(_strip(), None, prestate, 0.5)

        assert scaled.zone_colors == zones
        assert scaled.color == zones[0]

    def test_a_changed_brightness_ends_the_current_theme(self) -> None:
        """As Light.set_brightness() does: the painted colors no longer show."""
        zones = _shades(0.8, 0.4)
        prestate = PreState(
            power=True,
            color=zones[0],
            zone_colors=zones,
            _paint_record=PaintRecord(kind="theme", slug="calm"),
        )

        assert prestate_at(_strip(), None, prestate, 0.4)._paint_record is None


class TestPrestateAtOnComponents:
    """A light component scales by its own cells, and takes its stored colors."""

    @pytest.fixture
    def ceiling(self, monkeypatch: pytest.MonkeyPatch) -> ComponentMatrixLight:
        return build_rig(201, monkeypatch).light

    def _prestate(
        self, ceiling: ComponentMatrixLight, uplight: float, downlight: float
    ) -> PreState:
        tile = _shades(*[downlight] * 128)
        for position in component_positions(ceiling, "uplight"):
            tile[position] = _shades(uplight)[0]
        return PreState(
            power=True,
            color=tile[0],
            tile_colors=[tile],
            stored_colors={"uplight": _shades(0.6), "downlight": _shades(*[0.8] * 127)},
        )

    def _cells(
        self, ceiling: ComponentMatrixLight, prestate: PreState, name: ComponentName
    ) -> list[float]:
        assert prestate.tile_colors is not None
        tile = prestate.tile_colors[0]
        return [tile[p].brightness for p in component_positions(ceiling, name)]

    def _stored(self, prestate: PreState, name: str) -> list[float]:
        assert prestate.stored_colors is not None
        return _brightness(prestate.stored_colors[name])

    def test_a_component_scales_by_its_own_brightest_cell(self, ceiling) -> None:
        prestate = self._prestate(ceiling, uplight=0.2, downlight=0.8)

        scaled = prestate_at(ceiling, "uplight", prestate, 0.1)

        assert self._cells(ceiling, scaled, "uplight") == pytest.approx([0.1])
        assert self._stored(scaled, "uplight") == pytest.approx([0.3])
        assert self._cells(ceiling, scaled, "downlight") == [0.8] * 127
        assert self._stored(scaled, "downlight") == [0.8] * 127

    def test_a_dark_component_keeps_its_stored_colors(self, ceiling) -> None:
        prestate = self._prestate(ceiling, uplight=0.0, downlight=0.8)

        scaled = prestate_at(ceiling, "uplight", prestate, 0.3)

        assert scaled.stored_colors == prestate.stored_colors
        assert scaled.tile_colors == prestate.tile_colors

    def test_a_whole_light_scales_only_the_lit_components_stored_colors(
        self, ceiling
    ) -> None:
        prestate = self._prestate(ceiling, uplight=0.0, downlight=0.8)

        scaled = prestate_at(ceiling, None, prestate, 0.4)

        assert self._cells(ceiling, scaled, "downlight") == pytest.approx([0.4] * 127)
        assert self._stored(scaled, "downlight") == pytest.approx([0.4] * 127)
        assert self._cells(ceiling, scaled, "uplight") == [0.0]
        assert self._stored(scaled, "uplight") == [0.6]

    def test_a_component_whose_tile_was_never_read_is_left_alone(self, ceiling) -> None:
        prestate = PreState(power=True, color=_shades(0.8)[0])

        assert prestate_at(ceiling, "uplight", prestate, 0.3) == prestate
