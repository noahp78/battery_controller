"""External load forecasts shared through Home Assistant entity attributes."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from math import isfinite
from typing import Any

CONF_EXTERNAL_LOADS = "external_loads"
EXTERNAL_LOAD_SUBENTRY_TYPE = "external_load"
UNAVAILABLE = {"unknown", "unavailable"}
POLICIES = ("allow", "no_discharge", "suspend")


def timestamp(value: object) -> datetime:
    """Parse an absolute instant and normalize it before doing arithmetic."""
    if not isinstance(value, str):
        raise ValueError("A timestamp must be a string")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Timestamp requires a UTC offset")
    return parsed.astimezone(UTC)


def nonnegative(value: Any) -> float:
    """Parse a finite nonnegative value."""
    if isinstance(value, bool):
        raise ValueError("Expected a number")
    number = float(value)
    if not isfinite(number) or number < 0:
        raise ValueError("Expected a finite nonnegative number")
    return number


@dataclass(frozen=True)
class Interval:
    """Constant average electrical power over a half-open interval."""

    start: datetime
    end: datetime
    kw: float
    peak_kw: float | None = None


@dataclass(frozen=True)
class Forecast:
    """A validated snapshot. Empty intervals may assert zero until expiry."""

    generated: datetime
    expires: datetime
    intervals: tuple[Interval, ...]
    estimated: bool = False
    zero_gaps: bool = False
    metadata: Mapping[str, object] | None = None


@dataclass(frozen=True)
class LoadProvider:
    """User configuration for a single physical load."""

    name: str
    source: str
    kind: str = "sensor"
    enabled: bool = True
    policy: str = "allow"
    expected_kw: float = 0.0
    interval_minutes: int = 15
    max_age_minutes: int = 120
    history: str = "included"
    energy_sensor: str | None = None
    historical_kw: float = 0.0
    adapter: Mapping[str, Any] | None = None

    @property
    def key(self) -> str:
        """Identify the source and optional loadpoint within the same entity."""
        loadpoint = (self.adapter or {}).get("loadpoint")
        return f"{self.source}/{loadpoint}" if loadpoint is not None else self.source


def parse_forecast(
    attributes: Mapping[str, Any], now: datetime, max_age: int
) -> Forecast:
    """Validate a version 1 sensor snapshot."""
    version = attributes["schema_version"]
    if type(version) is not int or version != 1 or attributes["unit"] != "kW":
        raise ValueError("Unsupported forecast schema or unit")
    if not isinstance(attributes["source"], str) or not attributes["source"].strip():
        raise ValueError("Missing source")
    generated = timestamp(attributes["generated_at"])
    expires = timestamp(attributes["valid_until"])
    if (
        generated > now + timedelta(minutes=2)
        or expires <= max(now, generated)
        or generated + timedelta(minutes=max_age) <= now
    ):
        raise ValueError("Expired or future-dated forecast")
    interval = attributes.get("forecast_interval_minutes")
    if interval is not None and (type(interval) is not int or interval <= 0):
        raise ValueError("Invalid nominal interval")
    rows = attributes["forecast"]
    if not isinstance(rows, (list, tuple)) or len(rows) > 2880:
        raise ValueError("Invalid interval list")
    intervals = []
    for row in rows:
        start, end = timestamp(row["start"]), timestamp(row["end"])
        if start >= end:
            raise ValueError("Interval end must follow start")
        intervals.append(Interval(start, end, nonnegative(row["power_kw"])))
    intervals.sort(key=lambda item: item.start)
    if any(left.end > right.start for left, right in pairwise(intervals)):
        raise ValueError("Intervals within one provider may not overlap")
    return Forecast(
        generated,
        min(expires, generated + timedelta(minutes=max_age)),
        tuple(intervals),
        attributes.get("estimated") is True,
        attributes.get("zero_gaps") is True,
    )


def project(
    forecast: Forecast, start: datetime, end: datetime
) -> tuple[float, float, float]:
    """Return mean kW, covered fraction and peak kW in the tariff window."""
    seconds = (end - start).total_seconds()
    if seconds <= 0:
        return 0.0, 0.0, 0.0
    energy = covered = peak = 0.0
    for interval in forecast.intervals:
        if interval.start >= end:
            break
        overlap = (min(end, interval.end) - max(start, interval.start)).total_seconds()
        if overlap > 0:
            covered += overlap
            energy += interval.kw * overlap
            peak = max(
                peak, interval.peak_kw if interval.peak_kw is not None else interval.kw
            )
    if forecast.zero_gaps:
        covered = seconds
    return energy / seconds, covered / seconds, peak


@dataclass(frozen=True)
class LoadPlan:
    """Physical demand and bounds on explicit AC inverter actions."""

    total_kw: list[float]
    baseline_kw: list[float]
    peak_kw: list[float]
    policies: list[str]
    providers: dict[str, dict[str, Any]]


def combine_loads(
    gross_kw: Sequence[float],
    windows: Sequence[tuple[datetime, datetime]],
    providers: Sequence[tuple[LoadProvider, Forecast | None, str]],
    historical_kw: Callable[[str, datetime], float | None],
) -> LoadPlan:
    """Replace historical contributions only when they can be separated."""
    baseline = list(gross_kw)
    total = list(gross_kw)
    peak = list(gross_kw)
    policies = ["allow"] * len(windows)
    reports = {}
    for provider, forecast, status in providers:
        report: dict[str, Any] = {
            "name": provider.name,
            "status": status,
            "generated_at": forecast.generated.isoformat() if forecast else None,
            "expires_at": forecast.expires.isoformat() if forecast else None,
            "estimated": forecast.estimated if forecast else None,
            "policy": provider.policy,
            "forecast_kw": [],
            "applied_kw": [],
        }
        if forecast and forecast.metadata:
            report["source_details"] = dict(forecast.metadata)
        reports[provider.key] = report
        for i, (start, end) in enumerate(windows):
            power, coverage, high = (
                project(forecast, start, end) if forecast else (0.0, 0.0, 0.0)
            )
            report["forecast_kw"].append(power if coverage else None)
            if not provider.enabled:
                report["applied_kw"].append(None)
                continue
            if high > 0 and POLICIES.index(provider.policy) > POLICIES.index(
                policies[i]
            ):
                policies[i] = provider.policy
            historical = {
                "excluded": 0.0,
                "estimated": provider.historical_kw,
            }.get(provider.history)
            if provider.history == "measured" and provider.energy_sensor:
                historical = historical_kw(provider.energy_sensor, start)
            elif provider.history == "learned_idle":
                historical = historical_kw(provider.key, start)
            if historical is None:
                report["applied_kw"].append(None)
                # The historical total already includes the load. Reserve extra
                # grid headroom if a known scheduled peak exceeds that total.
                peak[i] += high
                continue
            historical = min(historical, baseline[i])
            baseline[i] -= historical
            contribution = power + historical * (1.0 - coverage)
            total[i] += contribution - historical
            peak[i] += max(contribution, high) - historical
            report["applied_kw"].append(contribution)
    return LoadPlan(total, baseline, peak, policies, reports)


def action_context(power_kw: float, net_ac_load_kw: float, policy: str) -> str:
    """Describe the selected setpoint against the modeled AC load and policy."""
    if policy == "suspend":
        return "external_priority_hold"
    if power_kw > 0:
        return (
            "charge_exceeds_ac_surplus"
            if power_kw + net_ac_load_kw > 0
            else "charge_with_ac_surplus"
        )
    if power_kw < 0:
        return (
            "discharge_into_ac_load"
            if net_ac_load_kw > 0
            else "discharge_grows_ac_surplus"
        )
    if policy == "no_discharge":
        return "discharge_blocked"
    return "idle_in_cost_optimized_schedule"


def appliance_profile(
    start: datetime,
    end: datetime,
    phases: Sequence[Sequence[float]],
    energy: float | None,
) -> tuple[Interval, ...]:
    """Scale program phase durations to the scheduled length and conserve energy."""
    length = end - start
    if length <= timedelta(0) or not phases:
        raise ValueError("Invalid appliance schedule")
    weights = [
        (nonnegative(duration), nonnegative(power)) for duration, power in phases
    ]
    minutes = sum(duration for duration, _ in weights)
    if any(duration == 0 for duration, _ in weights):
        raise ValueError("Empty appliance phase")
    raw_energy = (
        sum(duration * kw for duration, kw in weights)
        / minutes
        * length.total_seconds()
        / 3600.0
    )
    if energy and not raw_energy:
        raise ValueError("Positive energy requires an active phase")
    scale = energy / raw_energy if energy is not None and raw_energy else 1.0
    offset = 0.0
    result = []
    for duration, power in weights:
        left = start + length * (offset / minutes)
        offset += duration
        right = start + length * (offset / minutes)
        result.append(Interval(left, right, power * scale))
    return tuple(result)


def evcc_profile(
    loadpoint: Mapping[str, Any], expected_kw: float
) -> tuple[tuple[Interval, ...], bool]:
    """Use EVCC's planned slots or estimate an envelope from remaining energy."""
    if loadpoint["connected"] is not True or loadpoint.get("mode") == "off":
        return (), False
    slots = loadpoint.get("plan")
    if slots is not None and not isinstance(slots, (list, tuple)):
        raise ValueError("Invalid EVCC slot list")
    if slots:
        if len(slots) > 2880:
            raise ValueError("Too many EVCC slots")
        # Rate.value is a tariff. Only a distinct slot power field is power.
        if expected_kw <= 0 and any("power" not in row for row in slots):
            raise ValueError("EVCC slots require configured charging power")
        rows = sorted(
            (
                Interval(
                    timestamp(row["start"]),
                    timestamp(row["end"]),
                    nonnegative(row.get("power", expected_kw * 1000)) / 1000,
                )
                for row in slots
            ),
            key=lambda interval: interval.start,
        )
        if any(row.start >= row.end for row in rows) or any(
            a.end > b.start for a, b in pairwise(rows)
        ):
            raise ValueError("Invalid EVCC slot boundaries")
        return tuple(rows), any("power" not in row for row in slots)
    if (
        slots == []
        or not loadpoint.get("planProjectedStart")
        or not loadpoint.get("planProjectedEnd")
    ):
        return (), False
    start = timestamp(loadpoint["planProjectedStart"])
    end = timestamp(loadpoint["planProjectedEnd"])
    hours = (end - start).total_seconds() / 3600
    if hours <= 0:
        raise ValueError("Invalid EVCC charging window")
    remaining = loadpoint.get("remainingEnergy")
    if remaining is None:
        return (), True
    average = nonnegative(remaining) / hours
    if average == 0:
        return (), True
    if expected_kw and average > expected_kw:
        raise ValueError(
            "EVCC window cannot deliver the requested energy at configured power"
        )
    return (Interval(start, end, average, expected_kw or average),), True
