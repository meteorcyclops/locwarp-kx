"""Measured planting rate: petals used per minute, and per route speed.

Every planted flower uses one petal, so the fall of the current flower's
remaining count is the real planting rate.  Only one flower at one route
speed is measured at a time: a switch, a refill, a speed change or a gap in
watching starts a new segment.  Both ends use the median of a few samples,
so one misread count cannot move the result.

The live rate covers the last few minutes.  Closed segments accumulate into
per-speed buckets (whole m/s), so after driving a while at several speeds
the panel can show which one planted the most flowers per minute.
"""
from __future__ import annotations

from statistics import median
from typing import Any, Callable

WINDOW_SECONDS = 600.0        # live rate uses at most the last 10 minutes
LIVE_MIN_SECONDS = 120.0      # and needs 2 minutes before it is shown
SEGMENT_MIN_SECONDS = 60.0    # shorter per-speed segments are discarded
BUCKET_MIN_SECONDS = 300.0    # a speed is compared after 5 measured minutes
GAP_SECONDS = 60.0            # no sample for this long starts a new segment
REFILL_TOLERANCE = 2          # a count rising more than this is a refill
EDGE_SAMPLES = 3
MAX_BUCKETS = 20

Sample = tuple[float, int]


def _usage(head: list[Sample], tail: list[Sample]) -> tuple[float, float] | None:
    """``(petals used, seconds)`` from the median of head to the median of tail."""
    if len(head) < EDGE_SAMPLES or len(tail) < EDGE_SAMPLES:
        return None
    seconds = median(t for t, _ in tail) - median(t for t, _ in head)
    used = median(r for _, r in head) - median(r for _, r in tail)
    if seconds <= 0 or used < 0:
        return None
    return float(used), float(seconds)


class PlantingRate:
    def __init__(self, *, on_segment: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._on_segment = on_segment
        self._buckets: dict[int, list[float]] = {}
        self._reset()

    def _reset(self) -> None:
        self._flower: str | None = None
        self._speed: int | None = None
        self._head: list[Sample] = []     # first samples of the segment, never trimmed
        self._window: list[Sample] = []   # recent samples for the live rate
        self._count = 0
        self._rise: Sample | None = None  # one high read, held until confirmed

    def observe(self, at: float | None, flower: str | None, remaining: int | None,
                speed_mps: float | None) -> None:
        """One watching sample: frame time, current flower, its count, route speed."""
        if at is None or flower is None or remaining is None:
            return
        last = self._window[-1] if self._window else None
        if last is not None and at <= last[0]:
            return   # the same frame reported again
        speed = round(speed_mps) if isinstance(speed_mps, (int, float)) and speed_mps > 0.5 else None
        sample = (at, remaining)
        if last is None or flower != self._flower or speed != self._speed or at - last[0] > GAP_SECONDS:
            self.pause()
            self._flower, self._speed = flower, speed
        elif remaining > median(r for _, r in self._window[-EDGE_SAMPLES:]) + REFILL_TOLERANCE:
            # A refill keeps the count high; a misread does not repeat.  The
            # median of recent counts keeps one low misread from making the
            # true counts after it look like a refill.
            if self._rise is None:
                self._rise = sample
                return
            held, self._rise = self._rise, None
            self.pause()
            self._flower, self._speed = flower, speed
            self._append(held)
        else:
            self._rise = None
        self._append(sample)

    def _append(self, sample: Sample) -> None:
        if len(self._head) < EDGE_SAMPLES:
            self._head.append(sample)
        self._window.append(sample)
        self._count += 1
        while len(self._window) > 2 * EDGE_SAMPLES and self._window[0][0] < sample[0] - WINDOW_SECONDS:
            del self._window[0]

    def _segment_usage(self) -> tuple[float, float] | None:
        if self._count < 2 * EDGE_SAMPLES:
            return None
        return _usage(self._head, self._window[-EDGE_SAMPLES:])

    def pause(self) -> None:
        """Close the current segment (watcher stopped, switch, speed change)."""
        usage = self._segment_usage()
        if (self._speed is not None and usage is not None and usage[1] >= SEGMENT_MIN_SECONDS
                and (self._speed in self._buckets or len(self._buckets) < MAX_BUCKETS)):
            bucket = self._buckets.setdefault(self._speed, [0.0, 0.0])
            bucket[0] += usage[0]
            bucket[1] += usage[1]
            if self._on_segment is not None:
                self._on_segment({"speed_mps": self._speed, "petals": usage[0], "seconds": round(usage[1], 1),
                                  "per_minute": round(usage[0] / usage[1] * 60, 2)})
        self._reset()

    def snapshot(self) -> dict[str, Any]:
        live = _usage(self._window[:EDGE_SAMPLES], self._window[-EDGE_SAMPLES:]) \
            if len(self._window) >= 2 * EDGE_SAMPLES else None
        per_minute = window = None
        if live is not None and live[1] >= LIVE_MIN_SECONDS:
            per_minute, window = round(live[0] / live[1] * 60, 1), round(live[1])
        totals = {speed: list(values) for speed, values in self._buckets.items()}
        current = self._segment_usage()
        if self._speed is not None and current is not None and current[1] >= SEGMENT_MIN_SECONDS:
            bucket = totals.setdefault(self._speed, [0.0, 0.0])
            bucket[0] += current[0]
            bucket[1] += current[1]
        by_speed = [
            {"speed_mps": speed, "per_minute": round(used / seconds * 60, 1), "minutes": round(seconds / 60, 1)}
            for speed, (used, seconds) in sorted(totals.items()) if seconds >= BUCKET_MIN_SECONDS
        ][:MAX_BUCKETS]
        return {"per_minute": per_minute, "window_seconds": window, "speed_mps": self._speed, "by_speed": by_speed}


__all__ = ["PlantingRate"]
