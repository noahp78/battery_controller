"""Learn typical appliance programs from completed runs and a dedicated meter."""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from itertools import pairwise
from statistics import median
from typing import Any

from .external_loads import nonnegative
from .load_history import observed_fraction, state_intervals

_BINS = 12


def learn_profiles(
    activity: Sequence[Any],
    programs: Sequence[Any],
    power: Sequence[Any],
    running: Sequence[str],
    finished: Sequence[str],
    end: datetime,
) -> dict[str, list[tuple[float, float]]]:
    """Normalize complete runs to equal duration bins and take medians per bin."""

    def power_kw(state: Any) -> float | None:
        unit = state.attributes.get("unit_of_measurement")
        if unit not in ("W", "kW"):
            return None
        try:
            return nonnegative(state.state) / (1000 if unit == "W" else 1)
        except (TypeError, ValueError):
            return None

    power_rows = state_intervals(power, end, power_kw)
    samples: dict[str, list[list[float]]] = {}
    started: datetime | None = None
    program_index = 0
    for previous, current in pairwise(activity):
        if current.state in running:
            if previous.state not in running and previous.state not in (
                "unknown",
                "unavailable",
            ):
                started = current.last_updated
            continue
        if started is None:
            continue
        duration = current.last_updated - started
        if current.state in finished and timedelta(minutes=15) <= duration <= timedelta(
            hours=12
        ):
            while (
                program_index + 1 < len(programs)
                and programs[program_index + 1].last_updated <= started
            ):
                program_index += 1
            if programs and programs[program_index].last_updated <= started:
                program = programs[program_index].state
                if program not in ("unknown", "unavailable"):
                    bins = [
                        observed_fraction(
                            power_rows,
                            started + duration * (i / _BINS),
                            started + duration * ((i + 1) / _BINS),
                        )
                        for i in range(_BINS)
                    ]
                    if all(value is not None for value in bins):
                        samples.setdefault(program, []).append(
                            [value for value in bins if value is not None]
                        )
        started = None
    return {
        program: [(1.0, median(values)) for values in zip(*rows)]
        for program, rows in samples.items()
        if len(rows) >= 3
    }


async def read_program_profiles(
    hass: Any,
    adapter: Mapping[str, Any],
    end: datetime,
) -> dict[str, list[tuple[float, float]]]:
    """Load a bounded window of agreed program, activity and meter entity history."""
    from homeassistant.components.recorder.history import state_changes_during_period
    from homeassistant.helpers.recorder import get_instance

    start = end - timedelta(days=10)
    recorder = get_instance(hass)
    rows = []
    for key in ("running_entity", "program_entity", "power_entity"):
        entity = adapter[key]
        history = await recorder.async_add_executor_job(
            state_changes_during_period,
            hass,
            start,
            end,
            entity,
            False,
            False,
            30000,
        )
        states = history.get(entity, [])
        if len(states) >= 30000:
            return {}
        rows.append(states)
    return learn_profiles(
        rows[0],
        rows[1],
        rows[2],
        adapter.get("running_states", ["on", "running"]),
        adapter["finished_states"],
        end,
    )
