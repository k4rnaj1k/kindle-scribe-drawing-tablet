"""Conservative, pure coalescing policy for the ordered desktop event stream."""
from __future__ import annotations

from .events import PenFrame


def same_idle_hover(first: PenFrame | None, second: PenFrame) -> bool:
    """Only position-only, button-free, in-range hover frames are interchangeable.

    The dispatcher also requires the previous delivered frame to be in this
    same state, so the first hover after a contact/proximity/tool/button edge
    is not discarded. Pressure, tilt and distance changes are not coalesced.
    """
    if first is None:
        return False
    return (first.in_range and second.in_range
            and not first.touching and not second.touching
            and not first.button1 and not second.button1
            and not first.button2 and not second.button2
            and first.eraser == second.eraser
            and first.pressure == second.pressure == 0
            and first.tilt_x == second.tilt_x
            and first.tilt_y == second.tilt_y
            and first.distance == second.distance)
