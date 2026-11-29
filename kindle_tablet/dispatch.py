"""Bounded FIFO and conservative coalescing policy for the ordered desktop event stream."""
from __future__ import annotations

from collections import deque
import queue
import time

from .events import PenFrame


DISPATCH_CAPACITY = 1024


class DispatchQueue(queue.Queue):
    """Bounded FIFO with session-local, lock-consistent backlog diagnostics.

    Queue calls _put/_get with its existing mutex held. No extra lock or
    timestamp wrapper changes the immutable event interface.
    """

    def __init__(self, capacity=DISPATCH_CAPACITY):
        if capacity <= 0:
            raise ValueError("Dispatch capacity must be positive")
        super().__init__(maxsize=capacity)
        self._enqueued = deque()
        self.peak = 0
        self._max_wait_ns = 0

    def _put(self, item):
        super()._put(item)
        self._enqueued.append(time.monotonic_ns())
        self.peak = max(self.peak, self._qsize())

    def _get(self):
        item = super()._get()
        self._max_wait_ns = max(self._max_wait_ns,
                                time.monotonic_ns() - self._enqueued.popleft())
        return item

    def backlog(self):
        """Return depth, lifetime peak, oldest queued ms, max dequeued wait ms."""
        with self.mutex:
            oldest = time.monotonic_ns() - self._enqueued[0] if self._enqueued else 0
            return self._qsize(), self.peak, oldest / 1e6, self._max_wait_ns / 1e6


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
