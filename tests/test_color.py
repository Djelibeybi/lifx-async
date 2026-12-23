"""Tests for color utilities."""

from __future__ import annotations

import pytest

from lifx.color import HSBK, Colors
from lifx.const import (
    KELVIN_COOL,
    KELVIN_DAYLIGHT,
    KELVIN_NEUTRAL,
    KELVIN_SATURATED,
    KELVIN_WARM,
)
from lifx.protocol.protocol_types import LightHsbk


class TestHSBK:
    """Tests for HSBK color class."""

    def test_create_hsbk(self) -> None:
        """Test creating HSBK color."""
        color = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)
        assert color.hue == 180
        assert color.saturation == 0.5
        assert color.brightness == 0.75
        assert color.kelvin == 3500
        assert repr(color) == (
            f"HSBK(hue={color.hue}, saturation={color.saturation:.2f}, "
            f"brightness={color.brightness:.2f}, kelvin={color.kelvin})"
        )

    def test_validate_hue_range(self) -> None:
        """Test hue validation."""
        with pytest.raises(ValueError, match="Hue must be"):
            HSBK(hue=-10, saturation=0.5, brightness=0.5, kelvin=3500)

        with pytest.raises(ValueError, match="Hue must be"):
            HSBK(hue=400, saturation=0.5, brightness=0.5, kelvin=3500)

    def test_validate_saturation_range(self) -> None:
        """Test saturation validation."""
        with pytest.raises(ValueError, match="Saturation must be"):
            HSBK(hue=180, saturation=-0.1, brightness=0.5, kelvin=3500)

        with pytest.raises(ValueError, match="Saturation must be"):
            HSBK(hue=180, saturation=1.5, brightness=0.5, kelvin=3500)

    def test_validate_brightness_range(self) -> None:
        """Test brightness validation."""
        with pytest.raises(ValueError, match="Brightness must be"):
            HSBK(hue=180, saturation=0.5, brightness=-0.1, kelvin=3500)

        with pytest.raises(ValueError, match="Brightness must be"):
            HSBK(hue=180, saturation=0.5, brightness=1.5, kelvin=3500)

    def test_validate_kelvin_range(self) -> None:
        """Test kelvin validation."""
        with pytest.raises(ValueError, match="Kelvin must be"):
            HSBK(hue=180, saturation=0.5, brightness=0.5, kelvin=999)

        with pytest.raises(ValueError, match="Kelvin must be"):
            HSBK(hue=180, saturation=0.5, brightness=0.5, kelvin=10001)

    @pytest.mark.parametrize("kelvin", [1000, 10000])
    def test_extended_white_range_accepted(self, kelvin: int) -> None:
        """Firmware 4.148+ lights reach 1000-10000 K, so HSBK accepts it."""
        color = HSBK(hue=0, saturation=0.0, brightness=1.0, kelvin=kelvin)
        assert color.kelvin == kelvin
        assert color.to_protocol().kelvin == kelvin

    def test_from_rgb_red(self) -> None:
        """Test RGB to HSBK conversion for red."""
        color = HSBK.from_rgb(1.0, 0.0, 0.0)
        assert color.hue == pytest.approx(0, abs=1)
        assert color.saturation == pytest.approx(1.0, abs=0.01)
        assert color.brightness == pytest.approx(1.0, abs=0.01)
        assert color.kelvin == KELVIN_NEUTRAL

    def test_from_rgb_green(self) -> None:
        """Test RGB to HSBK conversion for green."""
        color = HSBK.from_rgb(0.0, 1.0, 0.0)
        assert color.hue == pytest.approx(120, abs=1)
        assert color.saturation == pytest.approx(1.0, abs=0.01)
        assert color.brightness == pytest.approx(1.0, abs=0.01)

    def test_from_rgb_blue(self) -> None:
        """Test RGB to HSBK conversion for blue."""
        color = HSBK.from_rgb(0.0, 0.0, 1.0)
        assert color.hue == pytest.approx(240, abs=1)
        assert color.saturation == pytest.approx(1.0, abs=0.01)
        assert color.brightness == pytest.approx(1.0, abs=0.01)

    def test_from_rgb_white(self) -> None:
        """Test RGB to HSBK conversion for white."""
        color = HSBK.from_rgb(1.0, 1.0, 1.0)
        assert color.saturation == pytest.approx(0.0, abs=0.01)
        assert color.brightness == pytest.approx(1.0, abs=0.01)

    def test_from_rgb_black(self) -> None:
        """Test RGB to HSBK conversion for black."""
        color = HSBK.from_rgb(0.0, 0.0, 0.0)
        assert color.saturation == pytest.approx(0.0, abs=0.01)
        assert color.brightness == pytest.approx(0.0, abs=0.01)

    def test_from_rgb_invalid_values(self) -> None:
        """Test RGB validation."""
        with pytest.raises(ValueError, match="Red must be between"):
            HSBK.from_rgb(-0.1, 0.0, 0.0)

        with pytest.raises(ValueError, match="Green must be between"):
            HSBK.from_rgb(0.0, 1.1, 0.0)

        with pytest.raises(ValueError, match="Blue must be between"):
            HSBK.from_rgb(0.0, 0.0, 2.0)

    def test_to_rgb_red(self) -> None:
        """Test HSBK to RGB conversion for red."""
        color = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)
        r, g, b = color.to_rgb()
        assert r == pytest.approx(1.0)
        assert g == pytest.approx(0.0)
        assert b == pytest.approx(0.0)

    def test_to_rgb_green(self) -> None:
        """Test HSBK to RGB conversion for green."""
        color = HSBK(hue=120, saturation=1.0, brightness=1.0, kelvin=3500)
        r, g, b = color.to_rgb()
        assert r == pytest.approx(0.0)
        assert g == pytest.approx(1.0)
        assert b == pytest.approx(0.0)

    def test_to_rgb_blue(self) -> None:
        """Test HSBK to RGB conversion for blue."""
        color = HSBK(hue=240, saturation=1.0, brightness=1.0, kelvin=3500)
        r, g, b = color.to_rgb()
        assert r == pytest.approx(0.0)
        assert g == pytest.approx(0.0)
        assert b == pytest.approx(1.0)

    def test_to_rgb_white(self) -> None:
        """Test HSBK to RGB conversion for white."""
        color = HSBK(hue=0, saturation=0.0, brightness=1.0, kelvin=3500)
        r, g, b = color.to_rgb()
        assert r == pytest.approx(1.0)
        assert g == pytest.approx(1.0)
        assert b == pytest.approx(1.0)

    def test_to_rgb_black(self) -> None:
        """Test HSBK to RGB conversion for black."""
        color = HSBK(hue=0, saturation=0.0, brightness=0.0, kelvin=3500)
        r, g, b = color.to_rgb()
        assert r == pytest.approx(0.0)
        assert g == pytest.approx(0.0)
        assert b == pytest.approx(0.0)

    def test_rgb_roundtrip(self) -> None:
        """Test RGB -> HSBK -> RGB roundtrip with floating-point precision."""
        original = (1.0, 128 / 255, 64 / 255)
        color = HSBK.from_rgb(*original)
        result = color.to_rgb()

        # Float roundtrip should be within floating-point epsilon
        assert result[0] == pytest.approx(original[0], abs=1e-10)
        assert result[1] == pytest.approx(original[1], abs=1e-10)
        assert result[2] == pytest.approx(original[2], abs=1e-10)

    def test_to_protocol(self) -> None:
        """Test conversion to protocol HSBK."""
        color = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)
        protocol = color.to_protocol()

        assert isinstance(protocol, LightHsbk)
        # Hue: 180/360 * 65535 = 32767.5
        assert protocol.hue == pytest.approx(32768, abs=1)
        # Saturation: 0.5 * 65535 = 32767.5
        assert protocol.saturation == pytest.approx(32768, abs=1)
        # Brightness: 0.75 * 65535 = 49151.25
        assert protocol.brightness == pytest.approx(49151, abs=1)
        assert protocol.kelvin == 3500

    @pytest.mark.parametrize(
        ("hue", "expected"),
        [
            (0, 0),
            (17, 3095),
            (100, 18204),
            (180, 32768),
            (359.9, 65518),
            (360, 0),
        ],
    )
    def test_to_protocol_hue_quantisation(self, hue: float, expected: int) -> None:
        """Test hue scales before rounding, not after.

        Rounding the 0-65536 scale factor first and dividing afterwards biases
        every arbitrary hue one LSB low (17 degrees gives 3094 instead of
        3095). The values here are exact so the correct expression cannot be
        swapped back for the biased one without a failure.
        """
        color = HSBK(hue=hue, saturation=1.0, brightness=1.0, kelvin=3500)

        assert color.to_protocol().hue == expected

    def test_from_protocol(self) -> None:
        """Test conversion from protocol HSBK."""
        protocol = LightHsbk(hue=32768, saturation=32768, brightness=49151, kelvin=3500)
        color = HSBK.from_protocol(protocol)

        assert color.hue == pytest.approx(180, abs=1)
        assert color.saturation == pytest.approx(0.5, abs=0.01)
        assert color.brightness == pytest.approx(0.75, abs=0.01)
        assert color.kelvin == 3500

    def test_protocol_roundtrip(self) -> None:
        """Test HSBK -> Protocol -> HSBK roundtrip."""
        original = HSBK(hue=120, saturation=0.8, brightness=0.6, kelvin=4000)
        protocol = original.to_protocol()
        result = HSBK.from_protocol(protocol)

        assert result.hue == pytest.approx(original.hue, abs=1)
        assert result.saturation == pytest.approx(original.saturation, abs=0.01)
        assert result.brightness == pytest.approx(original.brightness, abs=0.01)
        assert result.kelvin == original.kelvin

    def test_with_hue(self) -> None:
        """Test creating color with modified hue."""
        original = HSBK(hue=0, saturation=0.5, brightness=0.75, kelvin=3500)
        modified = original.with_hue(180)

        assert modified.hue == 180
        assert modified.saturation == 0.5
        assert modified.brightness == 0.75
        assert modified.kelvin == 3500
        # Original unchanged
        assert original.hue == 0

    def test_with_saturation(self) -> None:
        """Test creating color with modified saturation."""
        original = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)
        modified = original.with_saturation(1.0)

        assert modified.hue == 180
        assert modified.saturation == 1.0
        assert modified.brightness == 0.75
        assert modified.kelvin == 3500

    def test_with_brightness(self) -> None:
        """Test creating color with modified brightness."""
        original = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)
        modified = original.with_brightness(0.25)

        assert modified.hue == 180
        assert modified.saturation == 0.5
        assert modified.brightness == 0.25
        assert modified.kelvin == 3500

    def test_with_kelvin(self) -> None:
        """Test creating color with modified kelvin."""
        original = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)
        modified = original.with_kelvin(6500)

        assert modified.hue == 180
        assert modified.saturation == 0.5
        assert modified.brightness == 0.75
        assert modified.kelvin == 6500


class TestColors:
    """Tests for Colors presets."""

    def test_primary_colors(self) -> None:
        """Test primary color presets."""
        assert Colors.RED.hue == 0
        assert Colors.GREEN.hue == 120
        assert Colors.BLUE.hue == 240
        assert Colors.RED.saturation == 1.0
        assert Colors.RED.brightness == 1.0

    def test_white_variants(self) -> None:
        """Test white color presets."""
        assert Colors.WHITE_WARM.saturation == 0.0
        assert Colors.WHITE_WARM.kelvin == KELVIN_WARM
        assert Colors.WHITE_COOL.kelvin == KELVIN_COOL
        assert Colors.WHITE_DAYLIGHT.kelvin == KELVIN_DAYLIGHT

    def test_pastel_colors(self) -> None:
        """Test pastel color presets."""
        assert Colors.PASTEL_RED.hue == 0
        assert Colors.PASTEL_RED.saturation == 0.3
        assert Colors.PASTEL_GREEN.hue == 120
        assert Colors.PASTEL_BLUE.hue == 240


class TestHSBKThemeMethods:
    """Tests for theme-specific HSBK methods."""

    def test_clone(self) -> None:
        """Test cloning a color."""
        original = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)
        cloned = original.clone()

        # Values should be the same
        assert cloned.hue == original.hue
        assert cloned.saturation == original.saturation
        assert cloned.brightness == original.brightness
        assert cloned.kelvin == original.kelvin

        # Should be different objects
        assert cloned is not original

    def test_as_tuple(self) -> None:
        """Test converting color to protocol tuple."""
        color = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)
        hue_u16, sat_u16, bri_u16, kelvin = color.as_tuple()

        # Should return protocol uint16 values
        assert isinstance(hue_u16, int)
        assert isinstance(sat_u16, int)
        assert isinstance(bri_u16, int)
        assert isinstance(kelvin, int)

        # Values should be in valid ranges
        assert 0 <= hue_u16 <= 65535
        assert 0 <= sat_u16 <= 65535
        assert 0 <= bri_u16 <= 65535
        assert 1500 <= kelvin <= 9000

        # Verify approximate values
        assert hue_u16 == pytest.approx(32768, abs=1)  # 180/360 * 65535
        assert sat_u16 == pytest.approx(32768, abs=1)  # 0.5 * 65535
        assert bri_u16 == pytest.approx(49151, abs=1)  # 0.75 * 65535

    def test_as_dict(self) -> None:
        """Test converting color to dictionary."""
        color = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)
        color_dict = color.as_dict

        assert isinstance(color_dict, dict)
        assert color_dict["hue"] == 180
        assert color_dict["saturation"] == 0.5
        assert color_dict["brightness"] == 0.75
        assert color_dict["kelvin"] == 3500

    def test_as_dict_is_a_property(self) -> None:
        """Test as_dict is a property, matching every other class in the tree."""
        color = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)

        assert isinstance(type(color).as_dict, property)
        assert not callable(color.as_dict)

    def test_limit_distance_to_no_adjustment_needed(self) -> None:
        """Test limit_distance_to when hue is already within range."""
        color1 = HSBK(hue=100, saturation=1.0, brightness=1.0, kelvin=3500)
        color2 = HSBK(hue=120, saturation=1.0, brightness=1.0, kelvin=3500)

        result = color1.limit_distance_to(color2)
        # Difference is only 20 degrees, so no adjustment needed
        assert result.hue == color1.hue

    def test_limit_distance_to_adjustment_needed(self) -> None:
        """Test limit_distance_to when hue adjustment is needed."""
        red = HSBK(hue=10, saturation=1.0, brightness=1.0, kelvin=3500)
        blue = HSBK(hue=240, saturation=1.0, brightness=1.0, kelvin=3500)

        result = red.limit_distance_to(blue)
        # Red moves 90 degrees toward blue, down through 0 to 280
        assert result.hue == pytest.approx(280)

    @pytest.mark.parametrize(
        ("hue", "other_hue", "expected"),
        [
            pytest.param(300, 50, 30, id="past-360"),
            pytest.param(270.5, 20, 0.5, id="just-past-360"),
            pytest.param(270, 20, 0, id="exactly-360"),
            pytest.param(300, 180, 210, id="no-wrap"),
            pytest.param(30, 280, 300, id="below-0"),
            pytest.param(0, 180, 270, id="opposite"),
        ],
    )
    def test_limit_distance_to_moves_toward_target(
        self, hue: float, other_hue: float, expected: float
    ) -> None:
        """Test limit_distance_to moves toward the target and stays on the wheel."""
        color = HSBK(hue=hue, saturation=1.0, brightness=1.0, kelvin=3500)
        other = HSBK(hue=other_hue, saturation=1.0, brightness=1.0, kelvin=3500)

        assert color.limit_distance_to(other).hue == pytest.approx(expected)

    def test_average_single_color(self) -> None:
        """Test averaging a single color."""
        color = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)
        avg = HSBK.average([color])

        assert avg.hue == pytest.approx(color.hue, abs=1)
        assert avg.saturation == pytest.approx(color.saturation, abs=0.01)
        assert avg.brightness == pytest.approx(color.brightness, abs=0.01)
        assert avg.kelvin == color.kelvin

    def test_average_two_colors(self) -> None:
        """Test averaging two colors."""
        red = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)
        blue = HSBK(hue=240, saturation=1.0, brightness=1.0, kelvin=3500)

        avg = HSBK.average([red, blue])

        # Average saturation and brightness should be simple mean
        assert avg.saturation == pytest.approx(1.0, abs=0.01)
        assert avg.brightness == pytest.approx(1.0, abs=0.01)
        assert avg.kelvin == 3500

        # Hue should use circular mean (average of 0 and 240 should be 300 or 120)
        assert avg.hue == pytest.approx(120, abs=5) or avg.hue == pytest.approx(
            300, abs=5
        )

    def test_average_multiple_colors(self) -> None:
        """Test averaging multiple colors."""
        red = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)
        yellow = HSBK(hue=60, saturation=1.0, brightness=1.0, kelvin=3500)
        green = HSBK(hue=120, saturation=1.0, brightness=1.0, kelvin=3500)

        avg = HSBK.average([red, yellow, green])

        # All saturation and brightness should be 1.0
        assert avg.saturation == pytest.approx(1.0, abs=0.01)
        assert avg.brightness == pytest.approx(1.0, abs=0.01)

        # Hue should be somewhere between 0 and 120
        assert 0 <= avg.hue <= 120

    def test_average_wraparound_hues(self) -> None:
        """Test circular mean handles hue wraparound correctly."""
        # Hues close to 0 and 360 should average near 0, not 180
        color1 = HSBK(hue=10, saturation=1.0, brightness=1.0, kelvin=3500)
        color2 = HSBK(hue=350, saturation=1.0, brightness=1.0, kelvin=3500)

        avg = HSBK.average([color1, color2])

        # Average should be close to 0 (or 360), not 180
        assert avg.hue == pytest.approx(0, abs=10) or avg.hue == pytest.approx(
            360, abs=10
        )

    def test_average_empty_list(self) -> None:
        """Test averaging empty list raises error."""
        with pytest.raises(ValueError, match="Cannot average an empty list"):
            HSBK.average([])


class TestHSBKRawValues:
    """The getters and from_protocol expose raw, unrounded values."""

    def test_getters_return_unrounded_values(self) -> None:
        """Hue, saturation and brightness are returned without rounding."""
        color = HSBK(hue=180.7, saturation=0.123, brightness=0.456, kelvin=3500)

        # Previously these rounded to 181, 0.12 and 0.46 respectively.
        assert color.hue == 180.7
        assert color.saturation == 0.123
        assert color.brightness == 0.456

    def test_from_protocol_preserves_raw_precision(self) -> None:
        """from_protocol no longer quantises to integer hue / 2dp sat-bri."""
        # uint16 values that do not map cleanly to an integer degree or 2dp.
        protocol = LightHsbk(hue=12345, saturation=12345, brightness=54321, kelvin=4000)
        color = HSBK.from_protocol(protocol)

        assert color.hue == pytest.approx(12345 * 360 / 0x10000)
        assert color.saturation == pytest.approx(12345 / 0xFFFF)
        assert color.brightness == pytest.approx(54321 / 0xFFFF)
        # The raw values are explicitly NOT the old rounded forms.
        assert color.saturation != round(12345 / 0xFFFF, 2)

    def test_lerp_hsb_returns_unrounded(self) -> None:
        """lerp_hsb keeps full precision instead of rounding to 2dp."""
        start = HSBK(hue=0, saturation=0.0, brightness=0.0, kelvin=3500)
        end = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)

        mid = start.lerp_hsb(end, 1 / 3)

        assert mid.saturation == pytest.approx(1 / 3, abs=1e-6)
        assert mid.brightness == pytest.approx(1 / 3, abs=1e-6)
        assert mid.saturation != round(1 / 3, 2)

    def test_lerp_oklab_returns_unrounded(self) -> None:
        """lerp_oklab keeps full precision instead of rounding to 2dp."""
        red = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)
        blue = HSBK(hue=240, saturation=1.0, brightness=1.0, kelvin=3500)

        mid = red.lerp_oklab(blue, 0.5)

        # At least one channel carries more than 2 decimal places of precision.
        assert any(
            round(v, 2) != v for v in (mid.hue / 360, mid.saturation, mid.brightness)
        )

    def test_average_returns_unrounded(self) -> None:
        """average keeps full precision for hue/saturation/brightness."""
        colors = [
            HSBK(hue=0, saturation=0.1, brightness=0.1, kelvin=3500),
            HSBK(hue=0, saturation=0.1, brightness=0.1, kelvin=3500),
            HSBK(hue=0, saturation=0.2, brightness=0.2, kelvin=3500),
        ]

        avg = HSBK.average(colors)

        assert avg.saturation == pytest.approx(0.4 / 3, abs=1e-6)
        assert avg.brightness == pytest.approx(0.4 / 3, abs=1e-6)
        assert avg.saturation != round(0.4 / 3, 2)


class TestHSBKReplace:
    """replace overrides only the components that were supplied."""

    BASE = HSBK(hue=180, saturation=0.5, brightness=0.75, kelvin=3500)

    def test_no_arguments_preserves_every_component(self) -> None:
        """Supplying nothing returns an equivalent color."""
        replaced = self.BASE.replace()

        assert replaced.hue == 180
        assert replaced.saturation == 0.5
        assert replaced.brightness == 0.75
        assert replaced.kelvin == 3500

    @pytest.mark.parametrize(
        ("component", "value"),
        [
            ("hue", 200.0),
            ("saturation", 0.25),
            ("brightness", 0.1),
            ("kelvin", 2700),
        ],
    )
    def test_single_component_replaced_others_kept(
        self, component: str, value: float
    ) -> None:
        """Overriding one component leaves the other three untouched."""
        replaced = self.BASE.replace(**{component: value})

        assert getattr(replaced, component) == value
        for other in ("hue", "saturation", "brightness", "kelvin"):
            if other != component:
                assert getattr(replaced, other) == getattr(self.BASE, other)

    def test_multiple_components_replaced(self) -> None:
        """Several components can be overridden in one call."""
        replaced = self.BASE.replace(hue=200, brightness=0.2)

        assert replaced.hue == 200
        assert replaced.brightness == 0.2
        assert replaced.saturation == 0.5
        assert replaced.kelvin == 3500

    def test_all_components_replaced(self) -> None:
        """Overriding everything ignores the original entirely."""
        replaced = self.BASE.replace(
            hue=90, saturation=0.1, brightness=0.2, kelvin=9000
        )

        assert replaced.as_dict == {
            "hue": 90,
            "saturation": 0.1,
            "brightness": 0.2,
            "kelvin": 9000,
        }

    def test_returns_new_instance(self) -> None:
        """The original color is not mutated."""
        replaced = self.BASE.replace(brightness=0.0)

        assert replaced is not self.BASE
        assert self.BASE.brightness == 0.75

    def test_zero_values_are_not_treated_as_omitted(self) -> None:
        """Falsy overrides still replace the current value."""
        replaced = self.BASE.replace(hue=0, saturation=0.0, brightness=0.0)

        assert replaced.hue == 0
        assert replaced.saturation == 0.0
        assert replaced.brightness == 0.0

    def test_out_of_range_value_raises(self) -> None:
        """Supplied values are validated by the constructor."""
        with pytest.raises(ValueError, match="Hue must be"):
            self.BASE.replace(hue=400)

        with pytest.raises(ValueError, match="Kelvin must be"):
            self.BASE.replace(kelvin=999)


class TestHSBKSaturationPct:
    """saturation_pct exposes saturation as an unrounded percentage."""

    def test_endpoints(self) -> None:
        """Zero and full saturation map onto the percentage endpoints."""
        assert (
            HSBK(hue=0, saturation=0.0, brightness=1.0, kelvin=3500).saturation_pct
            == 0.0
        )
        assert (
            HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500).saturation_pct
            == 100.0
        )

    def test_keeps_full_precision(self) -> None:
        """The percentage is not rounded to a whole number."""
        color = HSBK(hue=0, saturation=0.1234, brightness=1.0, kelvin=3500)

        assert color.saturation_pct == pytest.approx(12.34)
        assert color.saturation_pct != round(color.saturation_pct)


class TestHSBKBrightnessPct:
    """brightness_pct exposes brightness as an unrounded percentage."""

    def test_endpoints(self) -> None:
        """Zero and full brightness map onto the percentage endpoints."""
        assert (
            HSBK(hue=0, saturation=0.0, brightness=0.0, kelvin=3500).brightness_pct
            == 0.0
        )
        assert (
            HSBK(hue=0, saturation=0.0, brightness=1.0, kelvin=3500).brightness_pct
            == 100.0
        )

    def test_keeps_full_precision(self) -> None:
        """The percentage is not rounded to a whole number."""
        color = HSBK(hue=0, saturation=0.0, brightness=0.1234, kelvin=3500)

        assert color.brightness_pct == pytest.approx(12.34)
        assert color.brightness_pct != round(color.brightness_pct)


class TestHSBKBrightnessUint8:
    """brightness_uint8 exposes brightness as an 8-bit value."""

    def test_endpoints(self) -> None:
        """Zero and full brightness map exactly onto the uint8 endpoints."""
        assert (
            HSBK(hue=0, saturation=0, brightness=0.0, kelvin=3500).brightness_uint8 == 0
        )
        assert (
            HSBK(hue=0, saturation=0, brightness=1.0, kelvin=3500).brightness_uint8
            == 255
        )

    def test_midpoint_rounds_to_nearest(self) -> None:
        """Half brightness rounds to the nearest uint8 rather than truncating."""
        assert (
            HSBK(hue=0, saturation=0, brightness=0.5, kelvin=3500).brightness_uint8
            == 128
        )

    def test_returns_int(self) -> None:
        """The value is an int, not a float."""
        value = HSBK(hue=0, saturation=0, brightness=0.42, kelvin=3500).brightness_uint8
        assert isinstance(value, int)

    @pytest.mark.parametrize("expected", range(256))
    def test_round_trips_every_uint8_value(self, expected: int) -> None:
        """Every uint8 brightness survives a trip through the float form."""
        color = HSBK(hue=0, saturation=0, brightness=expected / 255, kelvin=3500)

        assert color.brightness_uint8 == expected

    @pytest.mark.parametrize("wire", [1, 64, 128])
    def test_dim_but_lit_never_reports_zero(self, wire: int) -> None:
        """Any non-zero brightness reports at least 1.

        Rounding alone maps every wire brightness below 129/65535 to 0, and a
        light that is on but reporting brightness 0 reads as off to Home
        Assistant, which then writes that 0 back and switches it off.
        """
        color = HSBK(hue=0, saturation=0, brightness=wire / 65535, kelvin=3500)

        assert color.brightness_uint8 == 1

    @pytest.mark.parametrize("brightness", [0.0, 0.001, 0.25, 0.333, 0.9999, 1.0])
    def test_stays_within_uint8_range(self, brightness: float) -> None:
        """The result never escapes the 0-255 range."""
        value = HSBK(
            hue=0, saturation=0, brightness=brightness, kelvin=3500
        ).brightness_uint8

        assert 0 <= value <= 255


class TestHSBKEquality:
    """Equality and hashing are defined at uint16 (wire) granularity."""

    def test_equal_when_wire_representation_matches(self) -> None:
        """Colors differing only below uint16 resolution are equal."""
        color = HSBK(hue=34, saturation=0.75, brightness=0.902, kelvin=3500)
        roundtrip = HSBK.from_protocol(color.to_protocol())

        # Raw values now differ slightly, but the wire representation matches.
        assert roundtrip is not color
        assert roundtrip == color
        assert hash(roundtrip) == hash(color)

    def test_membership_uses_wire_equality(self) -> None:
        """A protocol round-tripped color is still found in a set/list."""
        color = HSBK(hue=39, saturation=0.75, brightness=0.902, kelvin=3500)
        roundtrip = HSBK.from_protocol(color.to_protocol())

        assert roundtrip in {color}
        assert roundtrip in [color]

    def test_not_equal_when_wire_representation_differs(self) -> None:
        """Distinct colors remain unequal."""
        red = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)
        blue = HSBK(hue=240, saturation=1.0, brightness=1.0, kelvin=3500)

        assert red != blue
        assert hash(red) != hash(blue)

    def test_eq_returns_not_implemented_for_non_hsbk(self) -> None:
        """Comparing against a non-HSBK object is not equal, not an error."""
        color = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)

        assert color != "not a color"
        assert (color == 42) is False


class TestHSBKLerpHsb:
    """Tests for HSBK.lerp_hsb shortest-path HSB interpolation."""

    def test_blend_zero_returns_self(self) -> None:
        """Blend=0.0 should return the start color."""
        c1 = HSBK(hue=120, saturation=0.8, brightness=0.6, kelvin=3500)
        c2 = HSBK(hue=240, saturation=0.4, brightness=1.0, kelvin=5000)
        result = c1.lerp_hsb(c2, 0.0)
        assert result.hue == c1.hue
        assert result.saturation == c1.saturation
        assert result.brightness == c1.brightness
        assert result.kelvin == c1.kelvin

    def test_blend_one_returns_other(self) -> None:
        """Blend=1.0 should return the end color (with kelvin from self)."""
        c1 = HSBK(hue=120, saturation=0.8, brightness=0.6, kelvin=3500)
        c2 = HSBK(hue=240, saturation=0.4, brightness=1.0, kelvin=5000)
        result = c1.lerp_hsb(c2, 1.0)
        assert result.hue == c2.hue
        assert result.saturation == c2.saturation
        assert result.brightness == c2.brightness
        assert result.kelvin == c1.kelvin  # kelvin preserved from self

    def test_midpoint_blends_saturation_and_brightness(self) -> None:
        """Midpoint should average saturation and brightness linearly."""
        c1 = HSBK(hue=0, saturation=0.0, brightness=0.0, kelvin=3500)
        c2 = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)
        result = c1.lerp_hsb(c2, 0.5)
        assert result.saturation == pytest.approx(0.5, abs=0.02)
        assert result.brightness == pytest.approx(0.5, abs=0.02)

    def test_shortest_path_hue_wrapping(self) -> None:
        """Hue interpolation 350->10 midpoint should go through 0, not 180."""
        c1 = HSBK(hue=350, saturation=1.0, brightness=1.0, kelvin=3500)
        c2 = HSBK(hue=10, saturation=1.0, brightness=1.0, kelvin=3500)
        result = c1.lerp_hsb(c2, 0.5)
        assert result.hue == pytest.approx(0, abs=1) or result.hue == pytest.approx(
            360, abs=1
        )

    def test_preserves_kelvin_from_self(self) -> None:
        """Kelvin should always come from self, not other."""
        c1 = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=2500)
        c2 = HSBK(hue=120, saturation=1.0, brightness=1.0, kelvin=6500)
        result = c1.lerp_hsb(c2, 0.5)
        assert result.kelvin == 2500


class TestHSBKLerpOklab:
    """Tests for HSBK.lerp_oklab perceptual Oklab interpolation."""

    def test_blend_zero_returns_self(self) -> None:
        """Blend=0.0 should return a color close to self (within rounding tolerance)."""
        c1 = HSBK(hue=120, saturation=0.8, brightness=0.6, kelvin=3500)
        c2 = HSBK(hue=240, saturation=0.4, brightness=1.0, kelvin=5000)
        result = c1.lerp_oklab(c2, 0.0)
        assert result.hue == pytest.approx(c1.hue, abs=1)
        assert result.saturation == pytest.approx(c1.saturation, abs=0.02)
        assert result.brightness == pytest.approx(c1.brightness, abs=0.02)
        assert result.kelvin == c1.kelvin

    def test_blend_one_returns_other(self) -> None:
        """Blend=1.0 should return a color close to other (with kelvin from self)."""
        c1 = HSBK(hue=120, saturation=0.8, brightness=0.6, kelvin=3500)
        c2 = HSBK(hue=240, saturation=0.4, brightness=1.0, kelvin=5000)
        result = c1.lerp_oklab(c2, 1.0)
        assert result.hue == pytest.approx(c2.hue, abs=1)
        assert result.saturation == pytest.approx(c2.saturation, abs=0.02)
        assert result.brightness == pytest.approx(c2.brightness, abs=0.02)
        assert result.kelvin == c1.kelvin  # kelvin preserved from self

    def test_midpoint_maintains_brightness(self) -> None:
        """Oklab midpoint of two full-brightness colors should not dip below 0.5."""
        c1 = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)
        c2 = HSBK(hue=120, saturation=1.0, brightness=1.0, kelvin=3500)
        result = c1.lerp_oklab(c2, 0.5)
        assert result.brightness >= 0.5

    def test_preserves_kelvin_from_self(self) -> None:
        """Kelvin should always come from self, not other."""
        c1 = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=2500)
        c2 = HSBK(hue=120, saturation=1.0, brightness=1.0, kelvin=6500)
        result = c1.lerp_oklab(c2, 0.5)
        assert result.kelvin == 2500

    def test_black_to_color_interpolation(self) -> None:
        """Interpolation from black to a color should work without errors."""
        black = HSBK(hue=0, saturation=0.0, brightness=0.0, kelvin=3500)
        red = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=3500)
        result = black.lerp_oklab(red, 0.5)
        # Should produce a valid color with some brightness
        assert result.brightness > 0.0
        assert result.kelvin == 3500


class TestSaturatedKelvin:
    """Kelvin 0 is device-reported wire state, not invalid user input."""

    def test_constructor_accepts_zero(self) -> None:
        """A fully saturated colour carries kelvin 0."""
        color = HSBK(hue=180, saturation=1.0, brightness=1.0, kelvin=KELVIN_SATURATED)

        assert color.kelvin == KELVIN_SATURATED

    def test_from_protocol_accepts_zero(self) -> None:
        """A device response carrying kelvin 0 parses instead of raising."""
        protocol = LightHsbk(hue=21845, saturation=65535, brightness=65535, kelvin=0)

        color = HSBK.from_protocol(protocol)

        assert color.kelvin == KELVIN_SATURATED
        assert color.saturation == pytest.approx(1.0)

    def test_replace_preserves_zero(self) -> None:
        """Changing one component must not re-reject the untouched kelvin."""
        color = HSBK.from_protocol(
            LightHsbk(hue=0, saturation=65535, brightness=65535, kelvin=0)
        )

        replaced = color.replace(brightness=0.25)

        assert replaced.brightness == pytest.approx(0.25)
        assert replaced.kelvin == KELVIN_SATURATED

    def test_with_methods_preserve_zero(self) -> None:
        """The with_* helpers carry kelvin 0 through unchanged."""
        color = HSBK(hue=0, saturation=1.0, brightness=1.0, kelvin=KELVIN_SATURATED)

        assert color.with_hue(90).kelvin == KELVIN_SATURATED
        assert color.with_saturation(0.5).kelvin == KELVIN_SATURATED
        assert color.with_brightness(0.5).kelvin == KELVIN_SATURATED

    def test_round_trip_writes_zero_back_unchanged(self) -> None:
        """Kelvin 0 is not clamped to MIN_KELVIN on the way back out."""
        protocol = LightHsbk(hue=0, saturation=65535, brightness=65535, kelvin=0)

        written = HSBK.from_protocol(protocol).replace(brightness=0.5).to_protocol()

        assert written.kelvin == KELVIN_SATURATED

    @pytest.mark.parametrize("kelvin", [500, 999, 10001, 12000])
    def test_out_of_range_still_raises(self, kelvin: int) -> None:
        """Genuinely bad user input is still rejected."""
        with pytest.raises(ValueError, match="Kelvin must be"):
            HSBK(hue=180, saturation=0.5, brightness=0.5, kelvin=kelvin)

    def test_negative_kelvin_raises(self) -> None:
        """Only exactly 0 is accepted below MIN_KELVIN."""
        with pytest.raises(ValueError, match="Kelvin must be"):
            HSBK(hue=180, saturation=0.5, brightness=0.5, kelvin=-1)
