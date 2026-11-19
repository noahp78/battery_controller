"""Pair physical demand and flexible-load measurements from Recorder."""

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from math import isfinite
from statistics import mean
from typing import Any

from homeassistant.util import dt as dt_util

from .external_loads import LoadProvider


def state_intervals(
    changes: Sequence[Any], end: datetime, classify: Callable[[Any], float | None]
) -> list[tuple[datetime, datetime, float | None]]:
    """Convert recorded states into intervals, retaining unavailable gaps."""
    times = [change.last_updated for change in changes]
    return [
        (left, right, classify(change))
        for change, left, right in zip(changes, times, [*times[1:], end])
        if left < right
    ]


def observed_fraction(
    intervals: Sequence[tuple[datetime, datetime, float | None]],
    start: datetime,
    end: datetime,
) -> float | None:
    """Average observed activity or power, rejecting partially covered hours."""
    covered = weighted = 0.0
    seconds = (end - start).total_seconds()
    for left, right, value in intervals:
        if left >= end:
            break
        overlap = (min(end, right) - max(start, left)).total_seconds()
        if value is not None and overlap > 0:
            covered += overlap
            weighted += overlap * value
    return weighted / seconds if seconds > 0 and covered >= seconds - 0.01 else None


def activity_history(
    hourly_net: Mapping[datetime, float],
    readings: Mapping[str, Mapping[datetime, float]],
    activity: Mapping[str, Sequence[tuple[datetime, datetime, float | None]]],
    weights: Mapping[str, float],
) -> dict[tuple[int, bool], dict[str, float]]:
    """Estimate historical flexible share by comparing observed idle and busy hours.

    The difference between the average hour and verified idle hours is shared
    across providers in proportion to expected power times observed activity.
    """
    buckets: dict[
        tuple[int, bool], list[tuple[float, dict[str, float], dict[str, float]]]
    ] = defaultdict(list)
    for instant, gross in hourly_net.items():
        meter = {name: values[instant] for name, values in readings.items()}
        fractions = {}
        for name, states in activity.items():
            fraction = observed_fraction(states, instant, instant + timedelta(hours=1))
            if fraction is None:
                break
            fractions[name] = fraction
        if len(fractions) == len(activity):
            local = dt_util.as_local(instant)
            buckets[local.hour, local.weekday() >= 5].append((gross, meter, fractions))
    results = {}
    for key, rows in buckets.items():
        idle = [
            gross - sum(meter.values())
            for gross, meter, seen in rows
            if not any(seen.values())
        ]
        if len(rows) < 3 or len(idle) < 2:
            continue
        gross_mean = mean(row[0] for row in rows)
        meters = {name: mean(meter[name] for _, meter, _ in rows) for name in readings}
        residual = max(0.0, gross_mean - sum(meters.values()) - mean(idle))
        weighted = {
            name: weights[name] * mean(seen[name] for _, _, seen in rows)
            for name in activity
        }
        total = sum(weighted.values())
        results[key] = {
            "gross": gross_mean,
            **meters,
            **{
                name: residual * weight / total if total else 0.0
                for name, weight in weighted.items()
            },
        }
    return results


async def read_activity_history(
    hass: Any,
    recorder: Any,
    providers: Sequence[LoadProvider],
    start: datetime,
    end: datetime,
) -> dict[str, list[tuple[datetime, datetime, float | None]]]:
    """Read explicit appliance running/idle history."""
    from homeassistant.components.recorder.history import state_changes_during_period

    result = {}
    for provider in providers:
        adapter = provider.adapter or {}
        entity = adapter["running_entity"]
        running = adapter.get("running_states", ["on", "running"])
        idle = adapter.get(
            "idle_states", ["off", "idle", "complete", "completed", "finished", "ready"]
        )
        changes = await recorder.async_add_executor_job(
            state_changes_during_period,
            hass,
            start,
            end,
            entity,
            True,
        )

        def classify(state: Any) -> float | None:
            if state.state in running:
                return 1.0
            return 0.0 if state.state in idle else None

        result[provider.key] = state_intervals(changes.get(entity, []), end, classify)
    return result


def valid_sample(gross: float, measured: Sequence[float], ceiling: float) -> bool:
    """Reject mismatched and corrupt samples without learning false zeros."""
    return (
        0 <= gross <= ceiling
        and all(isfinite(value) and value >= 0 for value in measured)
        and sum(measured) <= gross + 0.05
    )
