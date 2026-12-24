"""Tests for generated protocol types and packets."""

import logging
import typing

import pytest

from lifx.protocol import packets as packets_module
from lifx.protocol.base import CapabilityGetPacket, GetPacket, RequestPacket, SetPacket
from lifx.protocol.generator import CAPABILITY_GETS
from lifx.protocol.packets import (
    PACKET_REGISTRY,
    Device,
    Light,
    MultiZone,
    Sensor,
    Thread,
    Wifi,
)
from lifx.protocol.protocol_types import (
    DeviceService,
    FirmwareEffect,
    LightHsbk,
    LightWaveform,
    ThreadLinkHealth,
    ThreadRoutingRole,
    TileEffectParameter,
    TileEffectSkyType,
    WifiInterface,
    WifiSecurity,
)


class TestGeneratedEnums:
    """Test generated enum types."""

    def test_service_enum(self) -> None:
        """Test Service enum."""
        assert DeviceService.UDP == 1
        assert isinstance(DeviceService.UDP, int)

    def test_light_waveform_enum(self) -> None:
        """Test LightWaveform enum."""
        assert LightWaveform.SAW == 0
        assert LightWaveform.SINE == 1
        assert LightWaveform.HALF_SINE == 2
        assert LightWaveform.TRIANGLE == 3
        assert LightWaveform.PULSE == 4

    def test_firmware_effect_enum(self) -> None:
        """Test FirmwareEffect enum.

        FirmwareEffect merges MultiZoneEffectType and TileEffectType, and
        apply_firmware_effect_enum_quirk() lists its values explicitly rather
        than deriving them from protocol.yml. That means an effect type added
        upstream is dropped silently until the quirk is updated, so pin every
        member here: a regeneration that loses one fails the suite.
        """
        assert FirmwareEffect.OFF == 0
        assert FirmwareEffect.MOVE == 1
        assert FirmwareEffect.MORPH == 2
        assert FirmwareEffect.FLAME == 3
        assert FirmwareEffect.SKY == 5
        assert FirmwareEffect.COLOR_SWEEP == 6

        # Reserved protocol values (4, and MultiZone 2/3) stay unmapped
        assert {effect.value for effect in FirmwareEffect} == {0, 1, 2, 3, 5, 6}

    def test_sky_type_accepts_undocumented_value(self) -> None:
        """An undocumented sky type becomes a pseudo-member instead of raising.

        A Mirror running the Colour Sweep started from its button reports
        sky_type 13. The pseudo-member keeps the enum type and its value.
        """
        sky = TileEffectSkyType(13)

        assert isinstance(sky, TileEffectSkyType)
        assert sky == 13
        assert sky.name == "UNKNOWN_13"
        # Documented members still resolve to themselves, and the pseudo-member
        # is not added to the enum's membership
        assert TileEffectSkyType(2) is TileEffectSkyType.CLOUDS
        assert [member.value for member in TileEffectSkyType] == [0, 1, 2]

    def test_firmware_effect_accepts_undocumented_value(self) -> None:
        """An undocumented effect type becomes a pseudo-member instead of raising.

        LIFX say effect replies are polymorphic by effect type, so a reply can
        carry an effect type the protocol does not list.
        """
        effect = FirmwareEffect(99)

        assert isinstance(effect, FirmwareEffect)
        assert effect == 99
        assert effect.name == "UNKNOWN_99"
        assert FirmwareEffect(6) is FirmwareEffect.COLOR_SWEEP

    @pytest.mark.parametrize("enum", [FirmwareEffect, TileEffectSkyType])
    @pytest.mark.parametrize("value", [-1, 256, "13"])
    def test_open_enum_rejects_values_outside_uint8(
        self, enum: type[FirmwareEffect | TileEffectSkyType], value: object
    ) -> None:
        """Only a value that fits the uint8 wire field becomes a pseudo-member."""
        with pytest.raises(ValueError):
            enum(value)

    def test_effect_parameter_round_trips_undocumented_sky_type(self) -> None:
        """The undocumented sky type packs back to the byte the device sent."""
        data = bytes([0x0D]) + bytes(31)

        parameter, offset = TileEffectParameter.unpack(data)

        assert offset == 32
        assert parameter.sky_type == 13
        assert parameter.pack()[:1] == b"\x0d"


class TestGeneratedFields:
    """Test generated field structures."""

    def test_hsbk_creation(self) -> None:
        """Test creating HSBK color."""
        color = LightHsbk(
            hue=32768,
            saturation=65535,
            brightness=32768,
            kelvin=3500,
        )

        assert color.hue == 32768
        assert color.saturation == 65535
        assert color.brightness == 32768
        assert color.kelvin == 3500

    def test_hsbk_is_dataclass(self) -> None:
        """Test HSBK is a dataclass."""
        color = LightHsbk(hue=0, saturation=0, brightness=0, kelvin=3500)
        assert hasattr(color, "__dataclass_fields__")


class TestGeneratedPackets:
    """Test generated packet types."""

    def test_device_get_service(self) -> None:
        """Test Device.GetService packet."""
        packet = Device.GetService()
        assert packet.PKT_TYPE == 2

    def test_device_get_label(self) -> None:
        """Test Device.GetLabel packet."""
        packet = Device.GetLabel()
        assert packet.PKT_TYPE == 23

    def test_device_set_power(self) -> None:
        """Test Device.SetPower packet."""
        packet = Device.SetPower(level=65535)
        assert packet.PKT_TYPE == 21
        assert packet.level == 65535

    def test_device_state_label(self) -> None:
        """Test Device.StateLabel packet."""
        label = b"Test Label" + b"\x00" * 22
        packet = Device.StateLabel(label=label)
        assert packet.PKT_TYPE == 25
        assert packet.label == label

    def test_light_set_color(self) -> None:
        """Test Light.SetColor packet."""
        color = LightHsbk(hue=0, saturation=65535, brightness=32768, kelvin=3500)
        packet = Light.SetColor(
            color=color,
            duration=1000,
        )
        assert packet.PKT_TYPE == 102
        assert packet.color == color
        assert packet.duration == 1000

    def test_light_state(self) -> None:
        """Test Light.StateColor packet."""
        color = LightHsbk(hue=0, saturation=0, brightness=0, kelvin=3500)
        label = b"My Light" + b"\x00" * 24
        packet = Light.StateColor(
            color=color,
            power=65535,
            label=label,
        )
        assert packet.PKT_TYPE == 107
        assert packet.color == color
        assert packet.power == 65535
        assert packet.label == label

    def test_packet_is_dataclass(self) -> None:
        """Test packets are dataclasses."""
        packet = Device.GetService()
        assert hasattr(packet, "__dataclass_fields__")

    def test_packet_has_pkt_type(self) -> None:
        """Test all packets have PKT_TYPE class variable."""
        packets = [
            Device.GetService,
            Device.GetLabel,
            Device.SetPower,
            Light.SetColor,
            Light.StateColor,
        ]

        for packet_class in packets:
            assert hasattr(packet_class, "PKT_TYPE")
            assert isinstance(packet_class.PKT_TYPE, int)

    def test_sensor_get_ambient_light_packet(self) -> None:
        """Test SensorGetAmbientLight packet structure."""
        packet = Sensor.GetAmbientLight()

        assert packet.PKT_TYPE == 401
        assert packet.STATE_TYPE == 402
        assert hasattr(packet, "__dataclass_fields__")

    def test_sensor_state_ambient_light_packet(self) -> None:
        """Test SensorStateAmbientLight packet structure."""
        packet = Sensor.StateAmbientLight(lux=100.5)

        assert packet.PKT_TYPE == 402
        assert packet.lux == 100.5
        assert hasattr(packet, "__dataclass_fields__")

    def test_sensor_state_ambient_light_zero_lux(self) -> None:
        """Test SensorStateAmbientLight with zero lux."""
        packet = Sensor.StateAmbientLight(lux=0.0)

        assert packet.lux == 0.0

    def test_sensor_state_ambient_light_high_lux(self) -> None:
        """Test SensorStateAmbientLight with high lux value."""
        packet = Sensor.StateAmbientLight(lux=50000.0)

        assert packet.lux == 50000.0

    def test_sensor_packets_serialization(self) -> None:
        """Test sensor packet serialization roundtrip."""
        # Test GetAmbientLight (no fields)
        get_packet = Sensor.GetAmbientLight()
        packed = get_packet.pack()
        assert isinstance(packed, bytes)

        # Test StateAmbientLight with lux value
        state_packet = Sensor.StateAmbientLight(lux=250.75)
        packed = state_packet.pack()
        assert isinstance(packed, bytes)
        assert len(packed) == 4  # float32 is 4 bytes

        # Unpack and verify
        unpacked = Sensor.StateAmbientLight.unpack(packed)
        assert abs(unpacked.lux - 250.75) < 0.01  # Float comparison with tolerance


class TestThreadPackets:
    """Thread category packets added in protocol 0.12."""

    # Rloc16 0x2C00, 2 reserved, "OpenThread-c9d1" padded, role LEADER, 3 reserved,
    # link health: next hop 0x2800, LQI in 3 / out 2 in bits 2-5, margin 55 dB.
    STATE_INFO_BYTES = (
        bytes([0x00, 0x2C, 0, 0])
        + b"OpenThread-c9d1\x00"
        + bytes([6, 0, 0, 0])
        + bytes([0x00, 0x28, 0b0010_1100, 0, 0, 0, 55, 0])
    )

    def test_get_info_registers_packet_and_state_types(self) -> None:
        """ThreadGetInfo is packet 1200 and expects ThreadStateInfo 1201."""
        assert Thread.GetInfo.PKT_TYPE == 1200
        assert Thread.GetInfo.STATE_TYPE == 1201
        assert PACKET_REGISTRY[1201] is Thread.StateInfo
        assert Thread.GetInfo().pack() == b""

    def test_state_info_unpacks_golden_bytes(self) -> None:
        """A 32-byte ThreadStateInfo payload decodes field by field."""
        state = Thread.StateInfo.unpack(self.STATE_INFO_BYTES)

        assert state.rloc16 == 0x2C00
        assert state.network_name == b"OpenThread-c9d1\x00"
        assert state.role is ThreadRoutingRole.LEADER
        assert state.link_health == ThreadLinkHealth(
            rloc16=0x2800, link_quality_in=3, link_quality_out=2, link_margin_db=55
        )

    def test_state_info_round_trips(self) -> None:
        """Packing the decoded state reproduces the golden bytes exactly."""
        state = Thread.StateInfo.unpack(self.STATE_INFO_BYTES)

        assert state.pack() == self.STATE_INFO_BYTES
        assert len(self.STATE_INFO_BYTES) == 32


class TestWifiSetAccessPoint:
    """Packet 305 hands a device its home WiFi credentials."""

    def test_enums(self) -> None:
        assert [(m.name, m.value) for m in WifiInterface] == [
            ("UNKNOWN", 0),
            ("SOFT_AP", 1),
            ("STATION", 2),
        ]
        assert [(m.name, m.value) for m in WifiSecurity] == [
            ("UNKNOWN", 0),
            ("OPEN", 1),
            ("WEP_PSK", 2),
            ("WPA_TKIP_PSK", 3),
            ("WPA_AES_PSK", 4),
            ("WPA2_AES_PSK", 5),
            ("WPA2_TKIP_PSK", 6),
            ("WPA2_MIXED_PSK", 7),
        ]

    def test_pkt_type_and_registry(self) -> None:
        assert Wifi.SetAccessPoint.PKT_TYPE == 305
        assert PACKET_REGISTRY[305] is Wifi.SetAccessPoint

    def test_golden_bytes(self) -> None:
        expected = (
            b"\x02" + b"home".ljust(32, b"\0") + b"secret".ljust(64, b"\0") + b"\x05"
        )
        packet = Wifi.SetAccessPoint(
            interface=WifiInterface.STATION,
            ssid=b"home",
            password=b"secret",
            security=WifiSecurity.WPA2_AES_PSK,
        )

        data = packet.pack()

        assert len(data) == 98
        assert data == expected

        decoded = Wifi.SetAccessPoint.unpack(data)
        assert decoded.interface == WifiInterface.STATION
        assert decoded.ssid == b"home".ljust(32, b"\0")
        assert decoded.password == b"secret".ljust(64, b"\0")
        assert decoded.security == WifiSecurity.WPA2_AES_PSK


class TestWifiSetAccessPointSecrecy:
    """The WiFi password never reaches a repr or the unpack debug log."""

    GOLDEN = (
        b"\x02"
        + b"home".ljust(32, b"\0")
        + b"hunter2hunter2".ljust(64, b"\0")
        + b"\x05"
    )

    def test_repr_hides_password_but_shows_ssid(self) -> None:
        packet = Wifi.SetAccessPoint(
            interface=WifiInterface.STATION,
            ssid=b"home",
            password=b"hunter2hunter2",
            security=WifiSecurity.WPA2_AES_PSK,
        )

        text = repr(packet)

        assert "hunter2" not in text
        assert "password" not in text
        assert "home" in text

    def test_unpack_debug_log_redacts_password(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.DEBUG, logger="lifx.protocol.base"):
            packet = Wifi.SetAccessPoint.unpack(self.GOLDEN)

        assert "hunter2" not in caplog.text
        assert "<redacted>" in caplog.text
        assert "home" in caplog.text
        assert packet.password == b"hunter2hunter2".ljust(64, b"\0")


def _response_types(packet_class: type) -> tuple[type, ...]:
    """Resolve the response classes named by a request packet's generic base."""
    for base in getattr(packet_class, "__orig_bases__", ()):
        origin = typing.get_origin(base)
        if origin in (CapabilityGetPacket, GetPacket, RequestPacket):
            (argument,) = typing.get_args(base)
            assert isinstance(argument, typing.ForwardRef)
            resolved = eval(argument.__forward_arg__, vars(packets_module))  # noqa: S307
            return typing.get_args(resolved) or (resolved,)
    return ()


class TestGeneratedResponseTypes:
    """Generated request packets carry their response type in a generic base."""

    @pytest.mark.parametrize(
        "packet_class",
        [cls for cls in PACKET_REGISTRY.values() if cls._packet_kind == "GET"],
        ids=lambda cls: cls.__qualname__,
    )
    def test_get_packet_base_names_its_state(self, packet_class: type) -> None:
        """Every Get has a Get base with the State that STATE_TYPE names."""
        assert issubclass(packet_class, GetPacket | CapabilityGetPacket)
        response_types = _response_types(packet_class)
        assert response_types
        assert response_types[0].PKT_TYPE == packet_class.STATE_TYPE
        others = tuple(response.PKT_TYPE for response in response_types[1:])
        assert others == packet_class._other_reply_types

    @pytest.mark.parametrize(
        "packet_class",
        [cls for cls in PACKET_REGISTRY.values() if cls._packet_kind == "SET"],
        ids=lambda cls: cls.__qualname__,
    )
    def test_set_packet_uses_set_base(self, packet_class: type) -> None:
        """Every Set, CopyFrameBuffer included, subclasses SetPacket."""
        assert issubclass(packet_class, SetPacket)
        assert not issubclass(
            packet_class, GetPacket | CapabilityGetPacket | RequestPacket
        )

    def test_capability_gets_take_capability_base(self) -> None:
        """Exactly the Gets in CAPABILITY_GETS may resolve to StateUnhandled."""
        capability = {
            tuple(cls.__qualname__.split("."))
            for cls in PACKET_REGISTRY.values()
            if issubclass(cls, CapabilityGetPacket)
        }
        assert capability == CAPABILITY_GETS
        universal = [
            cls
            for cls in PACKET_REGISTRY.values()
            if cls._packet_kind == "GET" and not issubclass(cls, CapabilityGetPacket)
        ]
        assert all(issubclass(cls, GetPacket) for cls in universal)
        assert Device.GetLabel in universal

    def test_get_color_zones_resolves_to_both_zone_states(self) -> None:
        """A single-zone GetColorZones is answered with StateZone."""
        assert _response_types(MultiZone.GetColorZones) == (
            MultiZone.StateMultiZone,
            MultiZone.StateZone,
        )

    def test_echo_request_resolves_to_echo_response(self) -> None:
        assert issubclass(Device.EchoRequest, RequestPacket)
        assert _response_types(Device.EchoRequest) == (Device.EchoResponse,)

    @pytest.mark.parametrize(
        "packet_class",
        [
            cls
            for cls in PACKET_REGISTRY.values()
            if cls._packet_kind == "STATE"
            or cls in (Device.Acknowledgement, Device.EchoResponse)
        ],
        ids=lambda cls: cls.__qualname__,
    )
    def test_responses_are_plain_packets(self, packet_class: type) -> None:
        """Responses cannot be sent through request(), so they take no request base."""
        assert not issubclass(packet_class, GetPacket | SetPacket | RequestPacket)
