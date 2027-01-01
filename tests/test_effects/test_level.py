"""A participant's level: its range, its fade and how it scales colors."""

from __future__ import annotations

import math

import pytest

from lifx.color import HSBK
from lifx.effects.level import (
    Level,
    ShownLevel,
    check_duration,
    check_level,
    scale_frame,
)


class TestLevel:
    def test_a_level_is_full_by_default(self) -> None:
        level = Level()

        assert level.at(0.0) == 1.0
        assert level.target == 1.0

    def test_a_change_with_no_duration_applies_at_once(self) -> None:
        level = Level()

        level.change(0.3, 0.0, now=10.0)

        assert level.at(10.0) == 0.3
        assert level.target == 0.3

    @pytest.mark.parametrize(("start", "target"), [(1.0, 0.2), (0.2, 1.0)])
    def test_a_fade_follows_the_half_sine_curve(
        self, start: float, target: float
    ) -> None:
        level = Level(start)

        level.change(target, 4.0, now=10.0)

        for progress in (0.0, 0.25, 0.5, 0.75, 1.0):
            expected = start + (target - start) * (1 - math.cos(math.pi * progress)) / 2
            assert level.at(10.0 + 4.0 * progress) == pytest.approx(expected)
        assert level.at(99.0) == target
        assert level.target == target

    def test_a_change_during_a_fade_starts_from_the_level_at_that_moment(self) -> None:
        level = Level(1.0)
        level.change(0.2, 4.0, now=0.0)
        moment = level.at(1.0)

        level.change(0.9, 2.0, now=1.0)

        assert level.at(1.0) == pytest.approx(moment)
        assert level.at(2.0) == pytest.approx((moment + 0.9) / 2)
        assert level.at(3.0) == 0.9

    def test_a_copy_fades_on_by_itself(self) -> None:
        level = Level(1.0)
        level.change(0.2, 4.0, now=0.0)

        other = level.copy()
        level.change(1.0, 0.0, now=1.0)

        assert other.at(2.0) == pytest.approx(0.6)
        assert other.target == 0.2


@pytest.mark.parametrize("level", [0, -0.1, 1.01, math.nan, math.inf])
def test_a_level_out_of_range_is_refused(level: float) -> None:
    with pytest.raises(ValueError, match="greater than 0 and at most 1"):
        check_level(level)


@pytest.mark.parametrize("duration", [-0.1, math.nan, math.inf])
def test_a_duration_that_is_no_length_of_time_is_refused(duration: float) -> None:
    with pytest.raises(ValueError, match="duration"):
        check_duration(duration)


def test_scaling_a_frame_changes_brightness_alone_and_keeps_ratios() -> None:
    frame = [(1, 2, 60000, 3500), (3, 4, 30000, 0), (5, 6, 0, 2700)]

    assert scale_frame(frame, 0.5) == [
        (1, 2, 30000, 3500),
        (3, 4, 15000, 0),
        (5, 6, 0, 2700),
    ]


def test_scaled_colors_keep_hue_saturation_and_kelvin() -> None:
    from_frame = HSBK(120, 0.5, 0.8, 2700).with_brightness(0.4)

    assert scale_frame([HSBK(120, 0.5, 0.8, 2700).as_tuple()], 0.5)[0] == (
        from_frame.as_tuple()
    )


class TestShownLevel:
    """What the light shows trails its level by the transition it was sent."""

    def test_a_light_shows_full_until_something_is_sent(self) -> None:
        assert ShownLevel().at(10.0) == 1.0

    def test_a_transition_is_followed_in_a_straight_line(self) -> None:
        shown = ShownLevel()

        shown.send(0.5, 4.0, now=10.0)

        assert [shown.at(now) for now in (10.0, 11.0, 12.0, 14.0, 20.0)] == [
            1.0,
            0.875,
            0.75,
            0.5,
            0.5,
        ]

    def test_a_send_part_way_through_starts_from_what_shows(self) -> None:
        shown = ShownLevel()
        shown.send(0.5, 4.0, now=10.0)

        shown.send(0.25, 2.0, now=12.0)

        assert shown.at(12.0) == 0.75
        assert shown.at(13.0) == 0.5

    def test_a_copy_goes_its_own_way(self) -> None:
        shown = ShownLevel(0.5)
        other = shown.copy()

        shown.send(0.25, 0.0, now=1.0)

        assert other.at(1.0) == 0.5
