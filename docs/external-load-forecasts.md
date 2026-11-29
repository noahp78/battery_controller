# External Load Forecasts

Add **External load forecast** on the Battery Controller integration page under **Settings → Devices & services**. Add one provider per physical load or EVCC loadpoint. The integration can run without any providers. Each provider has its own source entity, name, enable switch, historical mode, power and freshness settings, and battery policy.

## Keep the baseline separate

The optimizer uses a gross consumption forecast learned from Recorder, then separates the portion normally attributable to scheduled loads. For each covered period it substitutes the provider's forecast for that portion. It uses the historical contribution wherever a provider leaves a gap, expires or goes offline.

| Historical mode | When to use it |
| --- | --- |
| Separately measured | Select a dedicated cumulative energy meter with statistics. Household and flexible load measurements must cover the same hour. At least two matching samples per weekday and local hour are required. |
| Learn from idle hours | For an appliance with a reliable running-state entity. Battery Controller compares gross load in verified idle hours with representative demand at the same local hour on workdays or weekends. It needs at least three complete hours in a bucket, including two with all such appliances idle. If multiple appliances run, their expected power and observed runtime determine how the estimated difference is shared. |
| Manually estimated | Enter a conservative estimate of the load's *usual hourly average*, in kW. For example, use 0.15 kW for 0.6 kWh typically used across four hours. The estimate is bounded by the learned gross load. |
| Outside the historical input | The load is physically separate from the selected historical measurement, or has never run in the historical period. Add the forecast in full. |
| Included, unknown share | Leave historical demand intact until the load's share can be separated. The forecast still reserves peak grid headroom and enforces the configured battery policy. |

Idle-hour comparisons can be biased by habits that correlate with appliance usage. Inspect the baseline and contribution during representative hours before relying on the estimate. With missing activity or incompatible meter data, the optimizer keeps the historical gross estimate for the affected hours. A shared kitchen power or cumulative energy meter belongs in a gross household measurement or a deliberately grouped provider. For a dishwasher sharing a meter with a boiling-water tap, use the dishwasher's own operation state with **Learn from idle hours**.

## Version 1 sensor attributes

This is a proposed vendor-independent contract. Place these keys directly on a Home Assistant sensor. The sensor state should be a valid value while the snapshot is usable. Use `unknown` or `unavailable` when reporting fails.

```json
{
  "schema_version": 1,
  "source": "dishwasher",
  "generated_at": "2026-11-19T16:00:00Z",
  "valid_until": "2026-11-20T16:00:00Z",
  "unit": "kW",
  "forecast_interval_minutes": 15,
  "forecast": [
    {"start": "2026-11-20T01:00:00Z", "end": "2026-11-20T01:15:00Z", "power_kw": 1.8},
    {"start": "2026-11-20T01:15:00Z", "end": "2026-11-20T01:30:00Z", "power_kw": 0.0}
  ]
}
```

- Include a UTC offset on every timestamp. Segment boundaries are half-open and durations are elapsed time. `forecast_interval_minutes` is optional descriptive metadata. Hourly, quarter-hour and irregular segments can coexist.
- `valid_until` is the freshness deadline for using the snapshot. Segments may cover a longer planning horizon. Battery Controller also enforces the configured maximum age. Republish a forecast when it changes and refresh its timestamps periodically.
- `power_kw` is average electrical power. Provide explicit zero for known idle segments. Gaps, including an empty array, mean missing information by default. Set `zero_gaps: true` only if omitted segments are known idle across the planning horizon. An empty array with `zero_gaps: true` means cancellation or known idle.
- Emit non-overlapping segments per source. Separate providers can overlap and their contributions add. Optional `estimated: true` appears in forecast diagnostics.
- Resampling integrates overlap energy and divides by the actual tariff-step duration, including the first partial step. Overlapping providers contribute independently. The planner conservatively sums their peaks when reserving grid capacity.

## EVCC

Choose provider type **EVCC**, set its rated charging power, and use one [EVCC State API](https://docs.evcc.io/en/reference/state/) source for multiple loadpoints. Set `loadpoint` to its one-based position in the API list. An example using Home Assistant's [REST integration](https://www.home-assistant.io/integrations/rest/) follows.

```yaml
rest:
  - resource: http://evcc.local:7070/api/state
    scan_interval: 30
    sensor:
      - name: EVCC plan data
        value_template: "{{ value_json.result.loadpoints | length }}"
        json_attributes_path: "$.result"
        json_attributes:
          - loadpoints
```

Adapter settings for the first loadpoint:

```yaml
loadpoint: 1
charging_entity: binary_sensor.evcc_garage_charging
```

You can also use a template or MQTT sensor carrying an individual loadpoint object, or map projected start and end, connection, mode and known **remaining** energy from existing Home Assistant entities. Example Adapter settings for entity mapping:

```yaml
connected_entity: binary_sensor.evcc_garage_connected
charging_entity: binary_sensor.evcc_garage_charging
start_entity: sensor.evcc_garage_plan_projected_start
end_entity: sensor.evcc_garage_plan_projected_end
remaining_energy_entity: sensor.evcc_garage_remaining_energy_kwh
required_energy_entity: sensor.evcc_garage_target_energy_kwh
deadline_entity: sensor.evcc_garage_deadline
power_entity: sensor.evcc_garage_charge_power
mode_entity: sensor.evcc_garage_mode
```

EVCC's `plan` supplies the actual charging windows. Its `Rate.value` is tariff or emissions intensity. Battery Controller uses configured charging power for slots lacking a separate wattage field and labels that estimate. A projected start/end pair plus remaining energy produces an average-energy estimate over that envelope. The configured charging power reserves peak grid headroom. Projected bounds alone leave the future profile unknown. When charging is active outside a plan, a short estimate uses current power if EVCC supplies it, or the configured estimate.

`planActive` identifies whether the current slot belongs to the plan, so a future plan may exist when that flag is off. The API also supplies `planTime` and `planEnergy` for deadline and target diagnostics. A session goal can include energy already delivered. Supply a remaining-energy value for the bounds-only fallback.

| Policy | Scheduled action |
| --- | --- |
| Allow | The battery may serve the load and charge within the site's configured grid capacity. |
| Block discharge | The battery may charge within grid limits. Discharge is omitted from the action set for any tariff interval overlapping this load. |
| Hold battery setpoint at zero | Omit both AC charge and discharge during overlapping intervals. Keep the existing EVCC priority automation to control hardware modes. Passive DC solar charging depends on the inverter. |

A live charging entity enforces the policy even when future EVCC data is missing. Tariff-window scheduling retains the most restrictive policy if loads overlap. Later windows remain available to prepare for other consumption. Set **Maximum grid import power** in Battery Controller and configure a real-time grid meter for a second charging cap during dispatch. The optimizer can limit the battery's own import. It cannot constrain an appliance or EV that already exceeds the connection rating. Existing EVCC priority automations remain the hardware control path.

## Dishwasher and other appliances

Choose **Scheduled appliance** and use the active schedule indicator as the source. Adapter keys can reference separate entities or the source can expose `start`, `end`, `program`, `running` and `energy_kwh` attributes. Start and finish may use dated `input_datetime` helpers or timestamp sensors with offsets. The following is an example profile, so measure or adjust the phases for the program you use.

```yaml
start_entity: input_datetime.dishwasher_planned_start
end_entity: input_datetime.dishwasher_expected_finish
program_entity: select.dishwasher_program
running_entity: sensor.dishwasher_operation
running_states: [running]
idle_states: [ready, inactive, finished]
finished_states: [finished]
profiles:
  eco:
    energy_kwh: 0.85
    phases:
      - [15, 1.8]
      - [75, 0.1]
      - [15, 1.5]
      - [45, 0.25]
```

The pairs are relative minutes and electrical kW. Timing is scaled to the scheduled run and power is normalized to the program energy when supplied. With no profile, the fallback uses the expected power or the energy over the schedule length. Clearing the active helper or reporting completion/cancellation removes the forecast. For a run already under way, supply the actual or planned start together with its running state.

To learn the shape from completed runs, also set `power_entity` to a dedicated W or kW measurement. Run state, program and an explicit finished state are required. At least three complete, metered runs of the same program are summarized into median power bins. A configured energy value continues to set the total. For a dishwasher with a shared meter, leave `power_entity` empty and use configured phase shapes.

## Planning, diagnostics and dashboard

The existing optimizer prices physical demand at the import or export tariff and optimizes the same SoC trajectory with its efficiency curves, degradation, minimum spread and PV inputs. The changes affect the candidate action set in both passes of dynamic programming. Forecast updates are debounced and compared at five-minute/0.1 kW granularity. Regular tariff-window replans still use exact data. Producers can depend on the same electricity tariff and weather sources. Battery Controller remains the consumer of forecasts and the owner of the battery schedule.

The **Combined load forecast** sensor exposes baseline, combined load and peak values. Its `providers` map exposes reported kW, applied kW, freshness and policy. The `decision_context` entries identify the actual scheduled action, SoC, grid charging headroom and external policy. The schedule sensor provides PV, import/export prices and battery power. The action context describes the explicit charge or discharge relative to forecast AC surplus, or identifies a priority hold. The planner does not assign counterfactual motives to individual actions. The standalone analyzer's existing model does not replay external dispatch constraints.

Enable the **Schedule** entity, install [ApexCharts Card](https://github.com/RomRider/apexcharts-card), and paste this [example card](examples/external-load-dashboard.yaml) into a manual card. Replace the two Battery Controller entity IDs and map the three example provider keys to your own. Forecast lists are omitted from Recorder to avoid recording large attributes on every refresh.

## Test installation and cost replay

Use a test Home Assistant instance with the integration directories from both feature branches. Copy each integration to `config/custom_components/` and restart. RoomMind needs its normal built frontend assets. Its branch documentation includes build instructions. The repository's HACS release configuration remains available for an authorized release.

The reproducible reference case uses a 6.03 kWh battery, 2.4 kW AC charge/discharge, 12.5–100% SoC, approximately 90% round-trip efficiency, €0.20 per full cycle and €0.02/kWh minimum spread. Run:

```shell
pytest -q -s tests/test_external_loads.py -k 'replay or reference'
```

In the evening heating and dishwasher replay, the historical-only schedule cost €1.5108 and the forecast-aware schedule cost €0.5423 against the same realized load, PV and tariffs. The evaluator includes battery wear and gives no value to terminal energy. In the EV priority replay, the historical-only schedule cost €0.1030 and the forecast-aware schedule cost −€0.6609, with the same hardware veto, 8 kW site limit and realized tariffs. The negative total reflects an assumed negative charging tariff. These are scenario results from specified inputs.
