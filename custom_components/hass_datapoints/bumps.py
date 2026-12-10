"""Find bursts of usage ("bumps") in an entity's history.

Pure functions, no Home Assistant imports, so they are easy to unit test and
safe to run in an executor.

Two modes:

* ``counter`` — cumulative meters (gas, water, energy totals). A bump is a run
  of increases where consecutive increases are no more than ``gap_minutes``
  apart. A decrease is treated as a meter reset, not as usage. The amount is
  the sum of the increases.
* ``level`` — instantaneous readings (power in W/kW, flow rate). A bump is a
  run of samples above a threshold. Unless given, the threshold is derived
  from a low-percentile baseline. The amount is the area above the baseline
  in value·hours (so W gives Wh), and the peak value is reported too.

Times are epoch milliseconds throughout.
"""

from __future__ import annotations

from typing import Any

_MS_PER_HOUR = 3_600_000
COUNTER_STATE_CLASSES = {"total", "total_increasing"}
COUNTER_DEVICE_CLASSES = {"gas", "energy", "water", "volume"}


def detect_mode(attributes: dict[str, Any]) -> str:
    """Return ``counter`` for cumulative meters, otherwise ``level``.

    The state class decides when it is set, so a ``measurement`` sensor (a tank
    level, say) is a level even with a water or volume device class. The device
    class is only a fallback for sensors without a state class.
    """
    state_class = attributes.get("state_class")
    if state_class in COUNTER_STATE_CLASSES:
        return "counter"
    if state_class:
        return "level"
    if attributes.get("device_class") in COUNTER_DEVICE_CLASSES:
        return "counter"
    return "level"


def _clean(
    points: list[list[float]] | list[tuple[float, float]], keep_gaps: bool = False
) -> list[tuple]:
    """Return sorted (time, value) pairs.

    With ``keep_gaps`` a point whose value is None (unavailable or unknown) is
    kept as ``(time, None)`` so callers can stop holding a value across it.
    """
    cleaned = []
    for point in points:
        try:
            t = float(point[0])
            if keep_gaps and point[1] is None:
                cleaned.append((t, None))
                continue
            v = float(point[1])
        except (TypeError, ValueError, IndexError):
            continue
        if v != v:  # NaN
            continue
        cleaned.append((t, v))
    cleaned.sort(key=lambda p: p[0])
    return cleaned


def counter_bumps(
    points: list, gap_minutes: float = 5, min_amount: float = 0
) -> list[dict[str, Any]]:
    """Group increases of a cumulative meter into bumps."""
    pts = _clean(points)
    gap_ms = gap_minutes * 60_000
    bumps: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    # Value before the latest drop. A meter that glitches to 0 and comes back
    # to about where it was has not been reset, so usage is measured from here.
    dropped_from: float | None = None
    for (t0, v0), (t1, v1) in zip(pts, pts[1:], strict=False):
        delta = v1 - v0
        if delta < 0:
            # A meter reset or a glitch; neither is usage.
            dropped_from = v0 if dropped_from is None else max(dropped_from, v0)
            continue
        if delta == 0:
            continue
        if dropped_from is not None:
            if v1 >= dropped_from * 0.99:
                delta = v1 - dropped_from
            dropped_from = None
            if delta <= 0:
                continue
        # The run starts at the previous reading when that reading is recent;
        # otherwise the usage happened at an unknown point in a long gap, so
        # attribute it to the moment the new reading arrived.
        # Home Assistant only records a reading when it changes, so nearly
        # every pair of readings is an increase; the gap check alone decides
        # whether this step continues the current bump.
        start = t0 if t1 - t0 <= gap_ms else t1
        if current is not None and start - current["end"] <= gap_ms:
            current["end"] = t1
            current["amount"] += delta
            current["steps"] += 1
        else:
            if current is not None:
                bumps.append(current)
            current = {"start": start, "end": t1, "amount": delta, "steps": 1}
    if current is not None:
        bumps.append(current)
    return [b for b in bumps if b["amount"] > min_amount]


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def default_threshold(values: list[float]) -> tuple[float, float]:
    """Return (baseline, threshold) for level mode.

    Baseline is the 20th percentile. The threshold sits a meaningful step above
    it: 20 % of the range to the maximum, or 25 % of the baseline itself,
    whichever is larger, so steady noise is not reported as bumps.
    """
    baseline = _percentile(values, 0.2)
    peak = max(values) if values else baseline
    step = max(0.2 * (peak - baseline), 0.25 * abs(baseline))
    return baseline, baseline + step


def level_bumps(
    points: list,
    threshold: float | None = None,
    gap_minutes: float = 5,
    min_amount: float = 0,
) -> list[dict[str, Any]]:
    """Find runs above a threshold in an instantaneous series."""
    pts = _clean(points, keep_gaps=True)
    values = [v for _, v in pts if v is not None]
    if len(values) < 2:
        return []
    baseline, auto_threshold = default_threshold(values)
    limit = auto_threshold if threshold is None else threshold
    if threshold is not None:
        baseline = min(baseline, threshold)
    gap_ms = gap_minutes * 60_000

    bumps: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for i, (t, v) in enumerate(pts):
        next_t = pts[i + 1][0] if i + 1 < len(pts) else t
        if v is None:
            # Unavailable: nothing is known until the next reading, so a bump
            # in progress ends here rather than holding its last value.
            if current is not None:
                bumps.append(current)
                current = None
            continue
        if v > limit:
            # Area of this step (sample holds until the next one) above baseline.
            area = (v - baseline) * max(0.0, next_t - t) / _MS_PER_HOUR
            if current is not None and t - current["end"] <= gap_ms:
                current["end"] = next_t
                current["amount"] += area
                current["peak"] = max(current["peak"], v)
            else:
                if current is not None:
                    bumps.append(current)
                current = {"start": t, "end": next_t, "amount": area, "peak": v}
        elif current is not None and t - current["end"] > gap_ms:
            bumps.append(current)
            current = None
    if current is not None:
        bumps.append(current)
    for bump in bumps:
        bump["baseline"] = baseline
        bump["threshold"] = limit
    return [b for b in bumps if b["amount"] > min_amount]


def find_bumps(
    points: list,
    mode: str,
    gap_minutes: float = 5,
    threshold: float | None = None,
    around_ms: float | None = None,
    min_amount: float = 0,
    cancel: Any = None,
) -> list[dict[str, Any]]:
    """Return bumps, nearest to ``around_ms`` first (else largest first).

    ``cancel`` is the runner's cancellation token. The scan is a single linear
    pass, so it is checked once before the work starts.
    """
    if cancel is not None and cancel.is_set():
        raise TimeoutError
    if mode == "counter":
        bumps = counter_bumps(points, gap_minutes, min_amount)
    else:
        bumps = level_bumps(points, threshold, gap_minutes, min_amount)
    for bump in bumps:
        bump["duration_minutes"] = round((bump["end"] - bump["start"]) / 60_000, 1)
    if around_ms is not None:

        def distance(bump: dict[str, Any]) -> float:
            if bump["start"] <= around_ms <= bump["end"]:
                return 0.0
            return min(abs(bump["start"] - around_ms), abs(bump["end"] - around_ms))

        bumps.sort(key=lambda b: (distance(b), -b["amount"]))
    else:
        bumps.sort(key=lambda b: -b["amount"])
    return bumps
