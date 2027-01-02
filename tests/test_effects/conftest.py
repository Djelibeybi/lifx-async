"""A controlled clock for software effects, and a record of what they send."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from lifx.animation.animator import AnimatorWriter

if TYPE_CHECKING:
    from lifx.devices.light import Light


class EffectClock:
    """The clock effects read, which moves only when a test moves it.

    The frame loop still wakes on the real event loop, so an effect goes on
    drawing frames, all at the one instant, until the test moves the clock.
    Real lights and emulators keep their own time.
    """

    def __init__(self) -> None:
        self.now = 1000.0

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def effect_clock(monkeypatch: pytest.MonkeyPatch) -> EffectClock:
    """Freeze the clock the frame loop, effect steps and level fades read."""
    clock = EffectClock()
    fake = SimpleNamespace(monotonic=lambda: clock.now)
    for module in ("frame_effect", "colorloop", "conductor", "overlap"):
        monkeypatch.setattr(f"lifx.effects.{module}.time", fake, raising=False)
    return clock


ProtocolColor = tuple[int, int, int, int]


class SentFrames:
    """The latest frame each participant's writer was given to send.

    Frames still go out to the light. They are recorded as the writer got
    them, before any light re-encodes them.
    """

    def __init__(self) -> None:
        self._latest: dict[tuple[str, str | None], list[ProtocolColor]] = {}
        self._counts: dict[tuple[str, str | None], int] = {}

    def record(self, writer: AnimatorWriter, frame: list[ProtocolColor]) -> None:
        key = (writer.animator._serial.to_string(), writer.component)
        self._latest[key] = list(frame)
        self._counts[key] = self._counts.get(key, 0) + 1

    async def next(self, light: Light, component: str | None = None) -> list[float]:
        """The brightness of each pixel of the next frame sent."""
        return [b / 65535 for _, _, b, _ in await self.next_frame(light, component)]

    async def next_frame(
        self, light: Light, component: str | None = None
    ) -> list[ProtocolColor]:
        """The next frame sent, drawn no sooner than this call."""
        key = (light.serial, component)
        seen = self._counts.get(key, 0)
        for _ in range(400):
            if self._counts.get(key, 0) > seen:
                return self._latest[key]
            await asyncio.sleep(0.005)
        raise AssertionError(f"no frame was sent to {key}")


@pytest.fixture
def sent_frames(monkeypatch: pytest.MonkeyPatch) -> SentFrames:
    """Record every frame effects hand to a light's writers."""
    sent = SentFrames()
    for name in ("send_frame", "stage"):
        original = getattr(AnimatorWriter, name)

        def recorded(
            self: AnimatorWriter,
            frame: list[ProtocolColor],
            *args: Any,
            _original: Any = original,
            **kwargs: Any,
        ) -> Any:
            sent.record(self, frame)
            return _original(self, frame, *args, **kwargs)

        monkeypatch.setattr(AnimatorWriter, name, recorded)
    return sent
