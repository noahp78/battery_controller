"""Read external load providers and trigger debounced optimization."""

import logging
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .appliance_history import read_program_profiles
from .external_loads import (
    Forecast,
    Interval,
    LoadProvider,
    POLICIES,
    UNAVAILABLE,
    appliance_profile,
    evcc_profile,
    nonnegative,
    parse_forecast,
    timestamp,
)


def _state(hass: HomeAssistant, entity_id: str | None) -> State | None:
    state = hass.states.get(entity_id) if entity_id else None
    return state if state and state.state not in UNAVAILABLE else None


class ExternalLoads:
    """Manage state subscriptions and translate sources into validated forecasts."""

    def __init__(
        self,
        hass: HomeAssistant,
        providers: list[LoadProvider],
        refresh: Callable[[], Awaitable[None]],
    ) -> None:
        self.hass = hass
        self.providers = providers
        self.has_enabled = any(provider.enabled for provider in providers)
        self._refresh = refresh
        self._debouncer: Debouncer[Coroutine[Any, Any, None]] | None = None
        self._unsub: Callable[[], None] | None = None
        self._expiry: Callable[[], None] | None = None
        self._last_signature: tuple[Any, ...] | None = None
        self._profiles: dict[str, dict[str, list[tuple[float, float]]]] = {}
        self._profile_timer: Callable[[], None] | None = None

    async def start(self, logger: logging.Logger) -> None:
        """Subscribe once to the sources and adapter inputs."""
        entity_ids = set()
        for provider in self.providers:
            if provider.enabled:
                entity_ids.add(provider.source)
                entity_ids.update(
                    value
                    for key, value in (provider.adapter or {}).items()
                    if key.endswith("_entity")
                )
        if any(self._can_learn(p) for p in self.providers):
            await self._refresh_profiles(dt_util.utcnow())
            self._profile_timer = async_track_time_interval(
                self.hass,
                self._refresh_profiles,
                timedelta(days=1),
            )
        if entity_ids:
            self._debouncer = Debouncer(
                self.hass,
                logger,
                cooldown=20,
                immediate=False,
                function=self._replan,
            )
            self._unsub = async_track_state_change_event(
                self.hass, entity_ids, self._changed
            )
            self._last_signature = self._signature()

    @callback
    def stop(self) -> None:
        """Remove listeners and pending callbacks."""
        if self._profile_timer:
            self._profile_timer()
        if self._unsub:
            self._unsub()
        if self._expiry:
            self._expiry()
        if self._debouncer:
            self._debouncer.async_shutdown()

    @staticmethod
    def _can_learn(provider: LoadProvider) -> bool:
        adapter = provider.adapter or {}
        return (
            provider.enabled
            and provider.kind == "appliance"
            and all(
                adapter.get(key)
                for key in (
                    "running_entity",
                    "program_entity",
                    "power_entity",
                    "finished_states",
                )
            )
        )

    async def _refresh_profiles(self, now: datetime) -> None:
        profiles = {}
        for provider in self.providers:
            if self._can_learn(provider):
                try:
                    profiles[provider.key] = await read_program_profiles(
                        self.hass, provider.adapter or {}, now
                    )
                except Exception as err:
                    logging.getLogger(__name__).debug(
                        "Could not learn appliance programs: %s", err
                    )
        self._profiles = profiles
        if self._debouncer:
            await self._debouncer.async_call()

    @callback
    def _changed(self, event: Event[Any]) -> None:
        if self._debouncer:
            self.hass.async_create_task(self._debouncer.async_call())

    @callback
    def _expired(self, now: datetime) -> None:
        self._expiry = None
        if self._debouncer:
            self.hass.async_create_task(self._debouncer.async_call())

    def snapshot(
        self, now: datetime
    ) -> list[tuple[LoadProvider, Forecast | None, str]]:
        """Read sources as an atomic snapshot on the HA event loop."""
        result = []
        for provider in self.providers:
            forecast = None
            status = "disabled"
            if provider.enabled:
                state = _state(self.hass, provider.source)
                if state is None:
                    status = "unavailable"
                else:
                    try:
                        forecast = self._read(provider, state, now)
                        status = "estimated" if forecast.estimated else "available"
                    except (
                        AttributeError,
                        IndexError,
                        KeyError,
                        TypeError,
                        ValueError,
                        OverflowError,
                    ):
                        status = "invalid_or_expired"
            result.append((provider, forecast, status))
        return result

    def _signature(self) -> tuple[Any, ...]:
        now = dt_util.utcnow()
        snapshots = self.snapshot(now)
        if self._expiry:
            self._expiry()
            self._expiry = None
        expiry = [
            expiry
            for provider, forecast, _ in snapshots
            if forecast is not None
            for expiry in (
                ([forecast.intervals[-1].end] if forecast.intervals else [])
                if provider.kind == "appliance"
                else [forecast.expires]
            )
            if expiry > now
        ]
        if expiry:
            self._expiry = async_call_later(self.hass, min(expiry) - now, self._expired)

        # Quantization filters tiny timing and modulation changes from MPC
        # receding-horizon updates. Tariff-boundary runs still read raw forecasts.
        def interval_signature(forecast: Forecast) -> tuple[Any, ...]:
            return tuple(
                (
                    round(row.start.timestamp() / 300),
                    round(row.end.timestamp() / 300),
                    round(row.kw, 1),
                    round(row.peak_kw or row.kw, 1),
                )
                for row in forecast.intervals
                if row.end > now
            )

        return tuple(
            (
                provider.key,
                status,
                forecast.zero_gaps if forecast else None,
                interval_signature(forecast) if forecast else (),
                self._charging(provider),
            )
            for provider, forecast, status in snapshots
        )

    async def _replan(self) -> None:
        signature = self._signature()
        if signature != self._last_signature:
            self._last_signature = signature
            await self._refresh()

    def _charging(self, provider: LoadProvider) -> bool:
        adapter = provider.adapter or {}
        charging_entity = adapter.get("charging_entity")
        if charging_entity:
            state = _state(self.hass, charging_entity)
            return state is not None and state.state == "on"
        if provider.kind == "evcc":
            state = _state(self.hass, provider.source)
            if state:
                try:
                    return (
                        self._loadpoint(provider, state.attributes).get("charging")
                        is True
                    )
                except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                    return False
        return False

    def active_policy(self) -> str:
        """Honor live EVCC priority even when its forecast is missing."""
        return max(
            (
                provider.policy
                for provider in self.providers
                if provider.enabled
                and provider.policy != "allow"
                and self._charging(provider)
            ),
            default="allow",
            key=POLICIES.index,
        )

    def _loadpoint(
        self, provider: LoadProvider, attrs: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        adapter = provider.adapter or {}
        if "loadpoint" in adapter:
            return cast(
                Mapping[str, Any], attrs["loadpoints"][adapter["loadpoint"] - 1]
            )
        if "connected_entity" not in adapter:
            return attrs
        connected = _state(self.hass, adapter["connected_entity"])
        if connected is None or connected.state not in ("on", "off"):
            raise ValueError("Missing EVCC connection state")
        fields: dict[str, Any] = {"connected": connected.state == "on"}
        if not fields["connected"]:
            return fields
        for key, field in (
            ("start_entity", "planProjectedStart"),
            ("end_entity", "planProjectedEnd"),
            ("remaining_energy_entity", "remainingEnergy"),
            ("required_energy_entity", "planEnergy"),
            ("deadline_entity", "planTime"),
            ("mode_entity", "mode"),
        ):
            if state := _state(self.hass, adapter.get(key)):
                fields[field] = state.state
        if power_state := _state(self.hass, adapter.get("power_entity")):
            unit = power_state.attributes.get("unit_of_measurement")
            if unit in ("W", "kW"):
                fields["chargePower"] = nonnegative(power_state.state) * (
                    1000 if unit == "kW" else 1
                )
        return fields

    def _read(self, provider: LoadProvider, state: State, now: datetime) -> Forecast:
        attrs = state.attributes
        if provider.kind == "sensor":
            return parse_forecast(attrs, now, provider.max_age_minutes)
        if provider.kind == "evcc":
            loadpoint = self._loadpoint(provider, attrs)
            rows, estimated = evcc_profile(loadpoint, provider.expected_kw)
            generated = (state.last_reported or state.last_updated).astimezone(UTC)
            expires = generated + timedelta(minutes=provider.max_age_minutes)
            if expires <= now:
                raise ValueError("Stale EVCC data")
            if self._charging(provider) and not any(
                row.start <= now < row.end for row in rows
            ):
                power = (
                    nonnegative(
                        loadpoint.get("chargePower") or provider.expected_kw * 1000
                    )
                    / 1000
                )
                step = timedelta(minutes=provider.interval_minutes)
                start = datetime.fromtimestamp(
                    int(now.timestamp() // step.total_seconds()) * step.total_seconds(),
                    UTC,
                )
                end = min(
                    (row.start for row in rows if row.start > now), default=start + step
                )
                rows = tuple(row for row in rows if row.start > now)
                rows = (Interval(start, min(end, start + step), power), *rows)
                estimated = True
            # A connected but unplanned vehicle may still charge on solar or
            # by manual intervention. Empty data is only known zero when off or disconnected.
            zero_gaps = (
                bool(rows)
                or loadpoint.get("connected") is False
                or loadpoint.get("mode") == "off"
            )
            details = {
                key: value
                for key in (
                    "connected",
                    "mode",
                    "planActive",
                    "planTime",
                    "planEnergy",
                    "remainingEnergy",
                    "planProjectedStart",
                    "planProjectedEnd",
                )
                if isinstance((value := loadpoint.get(key)), (str, int, float, bool))
            }
            details["charging"] = self._charging(provider)
            return Forecast(generated, expires, rows, estimated, zero_gaps, details)
        return self._appliance(provider, state, now)

    def _appliance(
        self, provider: LoadProvider, state: State, now: datetime
    ) -> Forecast:
        adapter = provider.adapter or {}
        attrs = state.attributes
        expires = now + timedelta(minutes=provider.max_age_minutes)
        if (
            state.state in ("off", "cancelled", "completed")
            or attrs.get("active") is False
        ):
            return Forecast(now, expires, (), zero_gaps=True)

        def read(key: str) -> Any:
            if entity_id := adapter.get(f"{key}_entity"):
                item = _state(self.hass, entity_id)
                if item is None:
                    raise ValueError("Missing appliance input")
                # A dated input_datetime has an absolute epoch, even over a fold.
                if (
                    key in ("start", "end")
                    and item.attributes.get("has_date")
                    and "timestamp" in item.attributes
                ):
                    return datetime.fromtimestamp(
                        item.attributes["timestamp"], UTC
                    ).isoformat()
                return item.state
            return attrs.get(key)

        phase_state = read("running")
        if isinstance(phase_state, bool):
            phase_state = "on" if phase_state else "off"
        if phase_state in adapter.get(
            "finished_states", ["completed", "finished", "cancelled"]
        ):
            return Forecast(now, expires, (), zero_gaps=True)
        start, end = timestamp(read("start")), timestamp(read("end"))
        if end <= now or (
            start < now
            and phase_state not in adapter.get("running_states", ["on", "running"])
        ):
            return Forecast(now, expires, (), zero_gaps=True)
        program = read("program")
        profile = adapter.get("profiles", {}).get(program, {})
        energy = profile.get("energy_kwh", attrs.get("energy_kwh"))
        if energy is not None:
            energy = nonnegative(energy)
        phases = (
            self._profiles.get(provider.key, {}).get(program)
            or profile.get("phases")
            or [(1, provider.expected_kw)]
        )
        rows = appliance_profile(start, end, phases, energy)
        return Forecast(now, min(expires, end), rows, estimated=True, zero_gaps=True)
