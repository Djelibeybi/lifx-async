"""What Ceiling and Mirror lights offer the software effects package.

The Conductor and the effect state manager draw on light components, power
them on and restore them through these functions rather than reaching into a
light's internals. They are not part of the public device API.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lifx.animation.animator import AnimatorWriter
    from lifx.animation.framebuffer import FrameBuffer
    from lifx.color import HSBK
    from lifx.devices.component.light import ComponentMatrixLight
    from lifx.devices.component.participant import ComponentName


def component_positions(
    light: ComponentMatrixLight, component: ComponentName
) -> tuple[int, ...]:
    """Buffer positions of a light component, in its zone order."""
    return light._component_positions(component)


def other_component(
    light: ComponentMatrixLight, component: ComponentName
) -> ComponentName:
    """The light's other light component."""
    return light._other_component(component)


async def component_writer(
    light: ComponentMatrixLight,
    component: ComponentName,
    duration_ms: int,
    *,
    whole_light: bool = False,
    canvas: FrameBuffer | None = None,
) -> AnimatorWriter:
    """Borrow the light's Animator to draw on one light component's slot.

    Args:
        light: The light the light component belongs to
        component: The light component's name
        duration_ms: Transition duration for the writer's frames
        whole_light: True if the writer draws this light component's share
            of a whole-light effect
        canvas: The canvas a whole-light effect that moved onto this light
            component started with, or None for the light component's own

    Returns:
        A writer whose frames land on the light component's slot
    """
    return await light._component_writer(
        component, duration_ms, whole_light=whole_light, canvas=canvas
    )


async def power_on_component(
    light: ComponentMatrixLight, component: ComponentName, duration: float
) -> None:
    """Turn on only one light component of a light that is off."""
    await light._power_on_component(component, duration)


def stored_colors_snapshot(
    light: ComponentMatrixLight,
) -> dict[str, list[HSBK] | None] | None:
    """Copy both light components' stored colours, or None before state exists."""
    return light._stored_colors_snapshot()


def color_choices(light: ComponentMatrixLight) -> Mapping[str, int]:
    """How many times each light component was given colors by name so far."""
    return light._color_choices.copy()


async def reinstate_stored_colors(
    light: ComponentMatrixLight,
    snapshot: dict[str, list[HSBK] | None],
    choices: Mapping[str, int] | None = None,
) -> None:
    """Put back stored colours copied before a software effect.

    Args:
        light: The light to put them back on
        snapshot: Both light components' stored colours
        choices: ``color_choices()`` from when the snapshot was taken, so a
            light component with a newer choice keeps it, or None to put back
            both regardless
    """
    await light._reinstate_stored_colors(snapshot, choices)


def undarkened(light: ComponentMatrixLight, tile: list[HSBK]) -> list[HSBK]:
    """Undo in a captured tile the darkening done for earlier effects.

    Args:
        light: The light the tile was captured from
        tile: The whole tile, in buffer order

    Returns:
        A copy in which each light component an effect left dark has its
        colours from before that effect
    """
    return light._undarkened(tile)


async def restore_component(
    light: ComponentMatrixLight,
    component: ComponentName,
    before: list[HSBK] | None,
    was_on: bool,
    snapshot: dict[str, list[HSBK] | None] | None,
) -> None:
    """Return one light component to its state before a software effect.

    Args:
        light: The light the light component belongs to
        component: The light component's name
        before: The whole tile, in buffer order, captured before the effect,
            or None if it could not be read
        was_on: Whether the light was on before the effect
        snapshot: Both light components' stored colours before the effect,
            or None if they were not known
    """
    await light._restore_component(component, before, was_on, snapshot)
