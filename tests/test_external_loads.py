"""Exercise external load inputs through the optimizer and Home Assistant flows."""

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.battery_controller.appliance_history import learn_profiles
from custom_components.battery_controller.battery_model import BatteryConfig
from custom_components.battery_controller.coordinator_loads import ExternalLoads
from custom_components.battery_controller.external_loads import (
    Forecast,
    Interval,
    LoadProvider,
    appliance_profile,
    combine_loads,
    evcc_profile,
    parse_forecast,
    project,
)
from custom_components.battery_controller.load_history import (
    activity_history,
    state_intervals,
)
from custom_components.battery_controller.optimizer import (
    _calculate_schedule_total_cost,
    optimize_battery_schedule,
)
from custom_components.battery_controller.zero_grid_controller import (
    ZeroGridController,
    ZeroGridControllerConfig,
)

NOW = datetime(2026, 11, 19, 16, tzinfo=UTC)
QUARTER = timedelta(minutes=15)


def payload(start=NOW, power=2.0):
    return {
        "schema_version": 1,
        "source": "example",
        "generated_at": (start - QUARTER).isoformat(),
        "valid_until": (start + timedelta(hours=2)).isoformat(),
        "unit": "kW",
        "forecast_interval_minutes": 15,
        "forecast": [
            {
                "start": start.isoformat(),
                "end": (start + QUARTER).isoformat(),
                "power_kw": power,
            }
        ],
    }


def test_fold_and_irregular_energy_projection():
    data = payload()
    data.update(
        {
            "generated_at": "2026-10-25T00:05:00Z",
            "valid_until": "2026-10-25T03:00:00Z",
            "forecast": [
                {
                    "start": "2026-10-25T02:50:00+02:00",
                    "end": "2026-10-25T02:20:00+01:00",
                    "power_kw": 2,
                },
                {
                    "start": "2026-10-25T02:20:00+01:00",
                    "end": "2026-10-25T02:35:00+01:00",
                    "power_kw": 0,
                },
            ],
        }
    )
    forecast = parse_forecast(data, datetime(2026, 10, 25, 0, 30, tzinfo=UTC), 120)
    start = datetime(2026, 10, 25, 1, tzinfo=UTC)
    assert project(forecast, start, start + timedelta(hours=1)) == pytest.approx(
        (2 / 3, 35 / 60, 2)
    )
    assert project(
        forecast, start + timedelta(hours=1), start + timedelta(hours=2)
    ) == (0, 0, 0)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", True),
        ("schema_version", 2),
        ("unit", "W"),
        ("source", ""),
        ("generated_at", "2026-11-19T16:00:00"),
        ("generated_at", "2026-11-19T17:00:00Z"),
        ("valid_until", "2026-11-18T16:00:00Z"),
        ("forecast_interval_minutes", 0),
        ("forecast", None),
    ],
)
def test_malformed_header(field, value):
    with pytest.raises((TypeError, ValueError)):
        parse_forecast({**payload(), field: value}, NOW, 120)


@pytest.mark.parametrize("power", [True, -1, float("nan"), float("inf")])
def test_rejects_invalid_power(power):
    with pytest.raises(ValueError):
        parse_forecast(payload(power=power), NOW, 120)


def test_overlaps_and_expiry_are_rejected():
    data = payload()
    data["forecast"].append(data["forecast"][0])
    with pytest.raises(ValueError, match="overlap"):
        parse_forecast(data, NOW, 120)
    with pytest.raises(ValueError, match="Expired"):
        parse_forecast(payload(), NOW, 10)


def test_combines_totals_and_restores_history_when_forecast_missing():
    start = NOW
    end = start + QUARTER
    meter = LoadProvider(
        "Heat pump",
        "sensor.hvac",
        history="measured",
        energy_sensor="sensor.heat_energy",
    )
    ev = LoadProvider("EV", "sensor.evcc", history="excluded", policy="no_discharge")
    dishwasher = LoadProvider(
        "Dishwasher", "sensor.dishwasher", history="learned_idle", policy="suspend"
    )
    scheduled_ev = Forecast(
        NOW, end, (Interval(start, start + timedelta(minutes=5), 6.0),), zero_gaps=True
    )
    explicit_zero = parse_forecast(payload(power=0), NOW, 120)
    plan = combine_loads(
        [1.5, 1.5],
        [(start, end), (end, end + QUARTER)],
        [
            (meter, None, "unavailable"),
            (ev, scheduled_ev, "available"),
            (dishwasher, explicit_zero, "available"),
        ],
        lambda field, _: {"sensor.heat_energy": 0.5, dishwasher.key: 0.3}.get(field),
    )
    assert plan.baseline_kw == pytest.approx([0.7, 0.7])
    assert plan.total_kw == pytest.approx([3.2, 1.5])
    assert plan.peak_kw == pytest.approx([7.2, 1.5])
    assert plan.policies == ["no_discharge", "allow"]
    assert plan.providers[dishwasher.key]["forecast_kw"] == [0.0, None]
    assert plan.providers[meter.key]["applied_kw"] == [0.5, 0.5]


def test_unknown_history_keeps_gross_but_reserves_grid_headroom():
    load = LoadProvider(
        "Dishwasher", "sensor.dishwasher", history="included", policy="suspend"
    )
    plan = combine_loads(
        [1.0],
        [(NOW, NOW + QUARTER)],
        [(load, parse_forecast(payload(), NOW, 120), "available")],
        lambda *_: None,
    )
    assert plan.baseline_kw == plan.total_kw == [1.0]
    assert plan.peak_kw == [3.0]
    assert plan.policies == ["suspend"]
    assert plan.providers[load.key]["applied_kw"] == [None]


def test_idle_learning_removes_typical_appliance_share():
    days = [datetime(2026, 11, day, 14, tzinfo=UTC) for day in (16, 17, 18, 19, 20)]
    gross = dict(zip(days, [1.0, 1.1, 2.4, 2.2, 20.0]))
    energy = {"heat": dict.fromkeys(days, 0.3)}
    changes = [
        SimpleNamespace(last_updated=day, state=state)
        for day, state in zip(days, ["off", "off", "on", "on", "unavailable"])
    ]
    readings = state_intervals(
        changes,
        days[-1] + QUARTER,
        lambda state: {"off": 0.0, "on": 1.0}.get(state.state),
    )
    learned = activity_history(
        gross, energy, {"dishwasher": readings}, {"dishwasher": 2.0}
    )
    bucket = next(iter(learned.values()))
    assert bucket == pytest.approx({"gross": 1.675, "heat": 0.3, "dishwasher": 0.625})
    assert bucket["gross"] - bucket["heat"] - bucket["dishwasher"] == pytest.approx(
        0.75
    )


def test_evcc_prefers_actual_discontinuous_slots():
    attrs = {
        "connected": True,
        "mode": "pv",
        "plan": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + QUARTER).isoformat(),
                "value": -0.22,
            },
            {
                "start": (NOW + 2 * QUARTER).isoformat(),
                "end": (NOW + 3 * QUARTER).isoformat(),
                "value": 0.14,
            },
        ],
        "planProjectedStart": NOW.isoformat(),
        "planProjectedEnd": (NOW + 3 * QUARTER).isoformat(),
    }
    rows, estimated = evcc_profile(attrs, 3.6)
    assert estimated
    assert len(rows) == 2
    assert rows[1].start - rows[0].end == QUARTER
    assert [row.kw for row in rows] == [3.6, 3.6]
    attrs.pop("plan")
    rows, estimated = evcc_profile({**attrs, "remainingEnergy": 1.8}, 3.6)
    assert estimated and rows[0].kw == pytest.approx(2.4)
    assert evcc_profile({**attrs, "connected": False}, 3.6) == ((), False)


async def test_evcc_shared_entity_and_appliance_cancellation_replan(hass, freezer):
    freezer.move_to(NOW)
    ev_attrs = {
        "connected": True,
        "plan": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + QUARTER).isoformat(),
                "value": 0.1,
            },
        ],
    }
    hass.states.async_set(
        "sensor.evcc", "ok", {"loadpoints": [ev_attrs, {**ev_attrs, "charging": True}]}
    )
    hass.states.async_set(
        "input_boolean.appliance",
        "on",
        {
            "start": NOW.isoformat(),
            "end": (NOW + 4 * QUARTER).isoformat(),
            "program": "eco",
        },
    )
    providers = [
        LoadProvider(
            "EV A",
            "sensor.evcc",
            kind="evcc",
            expected_kw=2.0,
            history="excluded",
            adapter={"loadpoint": 1},
        ),
        LoadProvider(
            "EV B",
            "sensor.evcc",
            kind="evcc",
            policy="suspend",
            expected_kw=3.0,
            history="excluded",
            adapter={"loadpoint": 2},
        ),
        LoadProvider(
            "Washer",
            "input_boolean.appliance",
            kind="appliance",
            expected_kw=1.0,
            history="excluded",
        ),
    ]
    replan = AsyncMock()
    loads = ExternalLoads(hass, providers, replan)
    await loads.start(logging.getLogger(__name__))
    try:
        plan = combine_loads(
            [0.5], [(NOW, NOW + QUARTER)], loads.snapshot(NOW), lambda *_: None
        )
        assert plan.total_kw == [6.5]
        assert plan.policies == ["suspend"]
        assert loads.active_policy() == "suspend"
        hass.states.async_set(
            "sensor.evcc",
            "ok",
            {"loadpoints": [ev_attrs, {**ev_attrs, "charging": False}]},
        )
        hass.states.async_set("input_boolean.appliance", "off")
        await hass.async_block_till_done()
        assert replan.await_count == 0
        freezer.move_to(NOW + timedelta(seconds=21))
        async_fire_time_changed(hass, NOW + timedelta(seconds=21))
        await hass.async_block_till_done()
        assert replan.await_count == 1
        assert loads.active_policy() == "allow"
        _, forecast, status = loads.snapshot(NOW + timedelta(seconds=21))[-1]
        assert status == "available" and forecast.zero_gaps and not forecast.intervals
        hass.states.async_set("sensor.evcc", "unavailable")
        assert loads.snapshot(NOW)[0][2] == "unavailable"
    finally:
        loads.stop()


def test_appliance_profile_and_learning_use_completed_runs():
    phases = appliance_profile(NOW, NOW + 4 * QUARTER, ((1, 2), (3, 0.2)), 1.4)
    assert sum(
        row.kw * (row.end - row.start).total_seconds() / 3600 for row in phases
    ) == pytest.approx(1.4)
    assert phases[0].kw > phases[1].kw
    activity, power = [], []
    programs = [SimpleNamespace(last_updated=NOW, state="eco")]
    for day in range(4):
        base = NOW + timedelta(days=day)
        activity.extend(
            SimpleNamespace(last_updated=base + timedelta(minutes=minute), state=state)
            for minute, state in [
                (0, "idle"),
                (1, "running"),
                (61, "completed" if day < 3 else "cancelled"),
            ]
        )
        power.extend(
            SimpleNamespace(
                last_updated=base + timedelta(minutes=minute),
                state=str(watts),
                attributes={"unit_of_measurement": "W"},
            )
            for minute, watts in [
                (0, 0),
                (1, 1500 if day < 3 else 5000),
                (16, 300),
                (61, 0),
            ]
        )
    learned = learn_profiles(
        activity, programs, power, ["running"], ["completed"], NOW + timedelta(days=4)
    )
    assert learned["eco"][:3] == [(1.0, 1.5)] * 3
    assert learned["eco"][3:] == [(1.0, 0.3)] * 9


async def test_external_load_ha_config_flow(hass, enable_custom_integrations):
    entry = MockConfigEntry(domain="battery_controller", version=6)
    entry.add_to_hass(hass)
    manager = hass.config_entries.subentries
    initial = await manager.async_init(
        (entry.entry_id, "external_load"), context={"source": "user"}
    )
    assert initial["type"] is FlowResultType.FORM
    invalid = await manager.async_configure(
        initial["flow_id"],
        user_input={
            "name": "Washer",
            "source": "sensor.washer",
            "kind": "appliance",
            "history": "learned_idle",
        },
    )
    assert invalid["errors"] == {"base": "invalid_load"}
    user_input = {
        "name": "Washer",
        "source": "sensor.washer",
        "kind": "appliance",
        "history": "learned_idle",
        "adapter": {"running_entity": "binary_sensor.washer_running"},
    }
    result = await manager.async_configure(initial["flow_id"], user_input=user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    sid = next(iter(entry.subentries))
    duplicate = await manager.async_init(
        (entry.entry_id, "external_load"), context={"source": "user"}
    )
    duplicate = await manager.async_configure(
        duplicate["flow_id"], user_input=user_input
    )
    assert duplicate["errors"] == {"base": "duplicate_load"}
    edit = await manager.async_init(
        (entry.entry_id, "external_load"),
        context={"source": "reconfigure", "subentry_id": sid},
    )
    edit = await manager.async_configure(
        edit["flow_id"], user_input={**user_input, "enabled": False}
    )
    assert edit["reason"] == "reconfigure_successful"
    assert entry.subentries[sid].data["enabled"] is False


def reference_battery(grid_kw=0):
    return BatteryConfig(
        capacity_kwh=6.03,
        min_soc_percent=12.5,
        max_soc_percent=100,
        max_charge_power_kw=2.4,
        max_discharge_power_kw=2.4,
        max_grid_power_kw=grid_kw,
    )


def test_optimizer_respects_priority_and_overlapping_peaks():
    config = reference_battery(8.0)
    result = optimize_battery_schedule(
        config,
        2.0,
        [-0.2, -0.2, 0.75, 0.5],
        [0.02, 0.02, 0.03, 0.12],
        [0.0] * 4,
        [0.4, 2.5, 7.0, 2.0],
        [1.0] * 4,
        external_peak_load_kw=[0.4, 7.5, 7.0, 2.0],
        external_policies=["suspend", "no_discharge", "no_discharge", "allow"],
    )
    assert result.power_schedule_kw[0] == 0
    assert 0 < result.power_schedule_kw[1] <= 0.5
    assert result.power_schedule_kw[2] >= 0
    assert result.power_schedule_kw[3] < 0
    assert min(result.soc_schedule_kwh) >= config.min_soc_kwh - 0.001


def test_compatibility_and_reference_cost_replay():
    config = reference_battery()
    # Cheap midday slots then expensive evening heating and dishwasher.
    # Replay both schedules against the same realized load and tariff.
    prices = [0.11, -0.02, 0.21, 0.43, 0.46, 0.20]
    export = [0.06, -0.01, 0.18, 0.03, 0.03, 0.06]
    pv = [0.2, 0.1, 1.0, 0.0, 0.0, 0.0]
    gross = [0.35, 0.35, 0.5, 0.4, 0.45, 0.4]
    actual = [0.35, 0.35, 0.5, 2.6, 2.15, 0.4]
    durations = [1.0] * len(prices)
    wear = 0.2 / (2 * (config.max_soc_kwh - config.min_soc_kwh))

    def optimize(loads, **kwargs):
        return optimize_battery_schedule(
            config,
            config.min_soc_kwh,
            prices,
            export,
            pv,
            loads,
            durations,
            wear,
            0.02,
            **kwargs,
        )

    legacy = optimize(gross)
    assert legacy == optimize(
        gross, external_peak_load_kw=gross, external_policies=["allow"] * len(gross)
    )
    aware = optimize(actual)

    def replay(result):
        return _calculate_schedule_total_cost(
            battery_config=config,
            power_schedule_kw=result.power_schedule_kw,
            soc_schedule_kwh=result.soc_schedule_kwh,
            price_forecast=prices,
            feed_in_forecast=export,
            pv_forecast=pv,
            consumption_forecast=actual,
            step_durations_hours=durations,
            degradation_cost_per_kwh=wear,
            terminal_price=0.0,
        )

    assert replay(aware) < replay(legacy) - 0.25
    print(
        f"Historical demand €{replay(legacy):.4f}, external forecasts €{replay(aware):.4f}"
    )


def test_minimum_soc_clears_deadband_and_does_not_integrate_discharge():
    battery = reference_battery()
    controller = ZeroGridController(ZeroGridControllerConfig(deadband_w=50), battery)
    controller.reset_setpoint(-20.0)
    for _ in range(40):
        result = controller.get_control_action(
            1000, battery.min_soc_kwh, 0.0, 0.0, "zero_grid"
        )
        assert result["target_power_w"] == controller.last_target_w == 0.0
    result = controller.get_control_action(
        1000, battery.min_soc_kwh + 0.1, 0.0, 0.0, "zero_grid"
    )
    assert result["target_power_w"] == pytest.approx(
        -1000 * controller.config.loop_gain
    )


async def test_matched_recorder_data_never_treats_missing_energy_as_zero(
    hass, monkeypatch
):
    """Read donor and household changes with the actual forecast model."""
    from homeassistant.components.recorder import util
    from custom_components.battery_controller.forecast_models import (
        ConsumptionForecastModel,
    )

    recorder = SimpleNamespace(async_add_executor_job=AsyncMock())
    monkeypatch.setattr(util, "get_instance", lambda _: recorder)
    household = "sensor.gross_energy"
    heat = "sensor.heat_energy"
    t1, t2, t3 = [NOW - timedelta(weeks=i) for i in range(3)]

    def statistic(instant, change):
        return {"start": instant.timestamp(), "change": change}

    recorder.async_add_executor_job.side_effect = [
        {household: [statistic(t1, 2), statistic(t2, 3), statistic(t3, 8)]},
        {heat: [statistic(t1, 1), statistic(t2, 1.5), statistic(t3, None)]},
    ]
    model = ConsumptionForecastModel(
        hass,
        gross_load_sensors=[household],
        flexible_providers=[
            LoadProvider(
                "Heat", "sensor.heat_fc", history="measured", energy_sensor=heat
            ),
        ],
    )
    await model.async_update_pattern()
    assert model.matched_load_history("gross", NOW + timedelta(weeks=1)) == 2.5
    assert model.matched_load_history(heat, NOW + timedelta(weeks=1)) == 1.25
    assert model.matched_load_history(heat, NOW + timedelta(hours=1)) is None
    assert recorder.async_add_executor_job.await_args.args[-2] == {"energy": "kWh"}


def test_reference_ev_priority_replay():
    """Plan for after EV priority rather than relying only on a hardware veto."""
    config = reference_battery(8.0)
    prices = [0.12, -0.12, 0.04, 0.45]
    export = [0.04, -0.01, 0.03, 0.02]
    pv = [0.0] * 4
    durations = [1.0] * 4
    legacy_load = [0.45, 0.4, 0.4, 0.4]
    actual = [0.45, 7.6, 0.4, 2.1]
    policies = ["allow", "suspend", "allow", "allow"]
    wear = 0.2 / (2 * (config.max_soc_kwh - config.min_soc_kwh))

    def optimize(loads, **kwargs):
        return optimize_battery_schedule(
            config,
            config.min_soc_kwh,
            prices,
            export,
            pv,
            loads,
            durations,
            wear,
            0.02,
            **kwargs,
        )

    legacy = optimize(legacy_load)
    aware = optimize(actual, external_peak_load_kw=actual, external_policies=policies)
    assert legacy.power_schedule_kw[1] > 0 and aware.power_schedule_kw[1] == 0

    def replay(schedule):
        # Both schedules face identical hardware priority and energy bounds.
        # Clip the legacy request that the existing automation would suppress.
        powers, soc = [], [config.min_soc_kwh]
        for power, policy in zip(schedule, policies):
            bounded = (
                0.0
                if policy == "suspend"
                else min(
                    (config.max_soc_kwh - soc[-1]) / config.charge_efficiency,
                    max(
                        power,
                        -(soc[-1] - config.min_soc_kwh) * config.discharge_efficiency,
                    ),
                )
            )
            powers.append(bounded)
            soc.append(
                soc[-1]
                + (
                    bounded * config.charge_efficiency
                    if bounded >= 0
                    else bounded / config.discharge_efficiency
                )
            )
        return _calculate_schedule_total_cost(
            config,
            powers,
            soc,
            prices,
            export,
            pv,
            actual,
            durations,
            wear,
            0.0,
        )

    legacy_cost, aware_cost = (
        replay(legacy.power_schedule_kw),
        replay(aware.power_schedule_kw),
    )
    assert aware_cost < legacy_cost
    print(
        f"EV priority replay, historical demand €{legacy_cost:.4f}, external forecasts €{aware_cost:.4f}"
    )


async def test_coordinator_passes_physical_load_and_policy_to_optimizer(
    hass, monkeypatch, optimization_run
):
    harness = optimization_run()
    provider = LoadProvider(
        "EV priority", "sensor.flexible_load", policy="no_discharge", history="excluded"
    )
    harness.coord.external_loads = ExternalLoads(hass, [provider], AsyncMock())
    monkeypatch.setattr(
        harness.coord.forecast_coordinator.consumption_model,
        "matched_load_history",
        lambda *_: None,
    )
    hass.states.async_set(
        "sensor.flexible_load", "scheduled", payload(start=harness.now, power=4)
    )
    harness.consumption = [0.5, 0.5]
    data = await harness.run()
    assert harness.captured["consumption"] == pytest.approx([1.5, 0.5])
    assert harness.captured["external_peak_load_kw"] == pytest.approx([4.5, 0.5])
    assert harness.captured["external_policies"] == ["no_discharge", "allow"]
    assert data["external_load_plan"].providers[provider.key]["forecast_kw"] == [
        1.0,
        None,
    ]
    assert data["external_decision_context"][0]["policy"] == "no_discharge"


async def test_evcc_mapped_entities_distinguish_disconnect_and_missing_bounds(hass):
    now = datetime.now(UTC)
    hass.states.async_set("sensor.evcc_source", "ready")
    hass.states.async_set("binary_sensor.ev_connected", "off")
    hass.states.async_set("sensor.ev_start", "unavailable")
    hass.states.async_set("sensor.ev_end", "unavailable")
    provider = LoadProvider(
        "EVCC",
        "sensor.evcc_source",
        kind="evcc",
        expected_kw=4.0,
        adapter={
            "connected_entity": "binary_sensor.ev_connected",
            "start_entity": "sensor.ev_start",
            "end_entity": "sensor.ev_end",
            "remaining_energy_entity": "sensor.ev_remaining",
            "deadline_entity": "sensor.ev_deadline",
        },
    )
    reader = ExternalLoads(hass, [provider], AsyncMock())
    _, idle, _ = reader.snapshot(now)[0]
    assert idle.zero_gaps and idle.metadata["connected"] is False
    hass.states.async_set("binary_sensor.ev_connected", "on")
    hass.states.async_set("sensor.ev_deadline", (now + timedelta(hours=4)).isoformat())
    _, missing, _ = reader.snapshot(now)[0]
    assert not missing.zero_gaps and missing.metadata["planTime"]
