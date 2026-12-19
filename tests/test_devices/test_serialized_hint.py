"""A device's serialized verdict, and the hint a caller can give (ADR 0003).

``Device.serialized`` is True for host firmware major version 1, False for any
other, and None until known. A caller that already knows passes it as
``serialized=`` to skip the firmware probe that setup otherwise sends alone
first; a verdict seen in a reply always outranks the hint.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from lifx.devices.base import Device, FirmwareInfo
from lifx.devices.ceiling import CeilingLight
from lifx.devices.hev import HevLight
from lifx.devices.infrared import InfraredLight
from lifx.devices.light import Light
from lifx.devices.matrix import MatrixLight
from lifx.devices.mirror import MirrorLight
from lifx.devices.multizone import MultiZoneLight
from lifx.network import device_gate

SERIAL = "d073d5d00001"
FIRMWARE = FirmwareInfo(build=0, version_major=1, version_minor=22)


class TestProperty:
    def test_unknown_until_learned(self) -> None:
        assert Light(SERIAL, "192.0.2.40").serialized is None

    def test_follows_any_reply_for_the_serial(self) -> None:
        light = Light(SERIAL, "192.0.2.40")

        device_gate.observe_host_firmware(SERIAL, None, 1)

        assert light.serialized is True

    def test_the_setter_sets_and_clears_a_hint(self) -> None:
        light = Light(SERIAL, "192.0.2.40")

        light.serialized = True
        assert light.serialized is True
        light.serialized = None
        assert light.serialized is None

    @pytest.mark.parametrize(
        "device_class",
        [
            Device,
            Light,
            InfraredLight,
            HevLight,
            MultiZoneLight,
            MatrixLight,
            CeilingLight,
            MirrorLight,
        ],
    )
    def test_every_constructor_takes_the_hint(self, device_class: type) -> None:
        device = device_class(SERIAL, "192.0.2.40", serialized=False)

        assert device.serialized is False

    def test_a_shared_verdict_reaches_every_object_for_the_serial(self) -> None:
        first = Light(SERIAL, "192.0.2.40", serialized=True)
        second = Light(SERIAL, "192.0.2.40")

        assert second.serialized is True is first.serialized


class TestFactories:
    async def test_from_ip_passes_the_hint_on(self) -> None:
        light = await Light.from_ip("192.0.2.40", serial=SERIAL, serialized=True)

        assert light.serialized is True

    async def test_connect_passes_the_hint_on(self) -> None:
        version = AsyncMock(return_value=AsyncMock(product=1))
        with (
            patch.object(Device, "get_version", version),
            patch(
                "lifx.devices.base.resolve_product_info",
                AsyncMock(return_value=None),
            ),
            patch(
                "lifx.devices.detection.get_device_class_for_product",
                return_value=Light,
            ),
        ):
            light = await Device.connect("192.0.2.40", serial=SERIAL, serialized=False)

        assert isinstance(light, Light)
        assert light.serialized is False


class TestProbe:
    async def test_a_device_of_unknown_firmware_is_probed(self) -> None:
        light = Light(SERIAL, "192.0.2.40")
        with patch.object(
            Light, "get_host_firmware", AsyncMock(return_value=FIRMWARE)
        ) as get:
            assert await light._probe_host_firmware() is FIRMWARE

        get.assert_awaited_once()

    @pytest.mark.parametrize("hint", [True, False])
    async def test_a_known_device_is_not_probed(self, hint: bool) -> None:
        light = Light(SERIAL, "192.0.2.40", serialized=hint)
        with patch.object(Light, "get_host_firmware", AsyncMock()) as get:
            assert await light._probe_host_firmware() is None

        get.assert_not_awaited()
