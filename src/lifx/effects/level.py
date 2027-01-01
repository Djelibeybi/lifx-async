"""An effect participant's level: the brightness that counts as full for it.

An effect draws brightness as a fraction of full. Each participant has its own
"full", its level, so what is sent is the drawn brightness times the level.
Two lights in one run can then sit at different brightnesses, while the zones
or pixels of each keep their brightness relative to each other.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Sequence

from lifx.color import HSBK

# One protocol-ready color: (hue, saturation, brightness, kelvin) as uint16
_ProtocolColor = tuple[int, int, int, int]


class Level:
    """One participant's level, and the fade it may be part-way through.

    The level at any moment is worked out from the clock, never by counting
    frames, so a late or dropped frame does not stretch a fade.

    Attributes:
        target: The level the participant is at, or is fading to
        version: A count that goes up with every change
        sent_version: The version colors were last sent to the light at, so
            an effect that writes only now and then knows to write again
    """

    __slots__ = (
        "_duration",
        "_start",
        "_started_at",
        "sent_version",
        "target",
        "version",
    )

    def __init__(self, level: float = 1.0) -> None:
        """Start at a steady level.

        Args:
            level: The level, more than 0 and at most 1
        """
        self.target = level
        self.version = 0
        self.sent_version = 0
        self._start = level
        self._started_at = 0.0
        self._duration = 0.0

    @property
    def unsent(self) -> bool:
        """Whether it changed since colors were last sent to the light.

        A starting level is not a change, so the light reaches it with the
        effect's own first frame or write.
        """
        return self.version != self.sent_version

    @property
    def ends_at(self) -> float:
        """When the last change is complete, on the clock it was given."""
        return self._started_at + self._duration

    def at(self, now: float) -> float:
        """The level at a moment.

        A fade follows the half-sine curve ``Light.set_brightness()`` asks a
        light for.

        Args:
            now: The moment, on ``time.monotonic()``
        """
        if self._duration == 0.0 or now >= self.ends_at:
            return self.target
        progress = max(0.0, (now - self._started_at) / self._duration)
        eased = (1 - math.cos(math.pi * progress)) / 2
        return self._start + (self.target - self._start) * eased

    def change(self, target: float, duration: float, now: float) -> None:
        """Move to another level, from wherever the level is now.

        Args:
            target: The level to move to
            duration: Seconds the move takes, or 0 to apply it at once
            now: The moment it starts, on ``time.monotonic()``
        """
        self._start = self.at(now)
        self.target = target
        self._started_at = now
        self._duration = duration
        self.version += 1

    def copy(self) -> Level:
        """An independent level at the same point of the same fade."""
        return copy.copy(self)


class ShownLevel:
    """The level a light itself shows, which trails its ``Level``.

    A level reaches the light with the next frame or write, and then only as
    fast as that one's transition. An effect that takes a light over reads
    colors dimmed by this level, not by the one its participant is at.
    """

    __slots__ = ("_duration", "_from", "_sent_at", "_to")

    def __init__(self, level: float = 1.0) -> None:
        """Start with a light that shows a steady level."""
        self._from = level
        self._to = level
        self._sent_at = 0.0
        self._duration = 0.0

    def at(self, now: float) -> float:
        """The level shown at a moment, part-way through a transition or not.

        Args:
            now: The moment, on ``time.monotonic()``
        """
        if now >= self._sent_at + self._duration:
            return self._to
        progress = max(0.0, (now - self._sent_at) / self._duration)
        return self._from + (self._to - self._from) * progress

    def send(self, level: float, duration: float, now: float) -> None:
        """Note colors sent to the light.

        Args:
            level: The level the colors were scaled by
            duration: Seconds the light takes to reach them
            now: The moment they were sent, on ``time.monotonic()``
        """
        self._from = self.at(now)
        self._to = level
        self._sent_at = now
        self._duration = duration

    def copy(self) -> ShownLevel:
        """An independent record of what the light shows."""
        return copy.copy(self)


def check_level(level: float) -> None:
    """Refuse a level that is not more than 0 and at most 1.

    Raises:
        ValueError: If the level is out of range
    """
    if not 0 < level <= 1:
        raise ValueError(
            f"brightness must be greater than 0 and at most 1, got {level}"
        )


def check_duration(duration: float) -> None:
    """Refuse a fade duration that is negative or not finite.

    Raises:
        ValueError: If the duration is negative, infinite or not a number
    """
    if not (math.isfinite(duration) and duration >= 0):
        raise ValueError(f"duration must be 0 or more seconds, got {duration}")


def scale_frame(frame: Sequence[_ProtocolColor], level: float) -> list[_ProtocolColor]:
    """Scale the brightness of a frame of protocol colors."""
    return [(h, s, round(b * level), k) for h, s, b, k in frame]


def scale_colors(colors: Sequence[HSBK], level: float) -> list[HSBK]:
    """Scale the brightness of colors, to full brightness at most."""
    return [
        color.with_brightness(min(1.0, color.brightness * level)) for color in colors
    ]
