# School design checks

Run the commands from the repository root.

```console
python examples/school/feasibility/run.py --validate
python examples/school/feasibility/run.py --workers 7
```

Use `--workers 1` for sequential execution, `--cases S0 S1` for a subset
or `--output-dir` to select a different parent directory. A new batch gets
its own dated folder. A file named `STOP` in that folder requests a stop.
The default phase length is 1,800 s, with 1,801 reports per phase.

The [progress log](../README.md#reading-the-progress-log) shows the current
water parcel count, link count and mean parcels per link. Each worker
reports at the start and end of each phase and roughly every 20 seconds
of elapsed computer time. It estimates the time left in the phase from
recent progress. The latest counts and unrounded mean are also available
in `phase_progress.json` as `parcels`, `links` and `parcels_per_link`.

## Edit the design loads

Use the `Patterns` sheet of `network_properties_feasibility.xlsx`. Enter
one positive design flow in L/min for each demand point and repeat that
value on every row. Different demand points may have different flows.
Use the assessment workbook for time-varying draws. Set mixer modes and
targets on the `Valves` sheet. The feasibility script uses these settings
for `max_hot` and overrides the individual washbasin taps for `max_cold`.
The supplied workbooks give the following design loads.

| Phase | Conditions |
| --- | --- |
| `circulation_only` | No fixture demand. Request the design circulation flow and check the delivered flow. |
| `max_hot` | All 12 washbasin taps request 38 °C. THAPPS calculates the inlet flow split. |
| `max_cold` | All 12 washbasin taps select the cold port exclusively. |

The draw checks each start from the **same** end-of-circulation bulk water and
pipe-wall temperatures in the generated `circulation_bulk.csv`. In the supplied cases,
all 44 demand points request 6 L/min simultaneously. Showers request 38 °C
and toilets draw cold water. Demand compensation reduces the pump command
to zero during both draws. Smaller loads may leave a residual circulation
request. The check compares the actual flow with that request. Selecting
the cold port specifies a flow path and cannot guarantee a temperature.

The waiting-time calculation uses the design flow of the individual
outlet. The pressure limits and velocity criteria are in `config.py`.
Each phase records the applied link roles and limits in `resolved_links.csv`. Changes to product dimensions
or insulation outside the [school specifications](../README.md#pipe-dimensions-and-insulation-requirements) appear as review notes
during validation and in `pipe_specification_notes` in each phase's
`check_summary.json`. The script keeps your dimensions.

## Controller and timing

In circulation alone and during stagnation, the valve control interval is
one second. With demand at any outlet, the solver checks for a steep inlet
temperature change. Both inlet profiles must support a full-port shortcut.
If any water parcel contradicts a proposed shortcut, the solver evaluates
the heat balance directly and refines the interval. If the ordered walk misses the target mean by
more than 10⁻⁹ K, the solver checks the heat balance across both inlet
profiles. It changes the split only if the mean error improves by more
than 10⁻⁹ K. Such a correction also triggers refinement during a draw.
Otherwise the ordinary mixing trigger is a range of at
least 2 K, calculated by weighting the temperature range of the selected
water at each port by that port's flow fraction and adding the two values.

When any trigger occurs, the solver discards the one-second preview and
solves five successive 0.2 s intervals. Each interval updates the valve
settings, hydraulics, transport and heat transfer. A controlled interval
mean can still contain shorter temperature excursions. The controller
diagnostics count accepted decisions separately from refinement triggers.
In each phase summary, `residual_balance` counts accepted fallback splits.
The `residual` field in `refinement_triggers` counts discarded previews
that would have needed that correction. Time refinement remains off
during circulation alone.

For zero-demand circulation the two workflows can reuse a validated
source-equilibrium pressure reference after a native solver recovery.
Every reuse solves the current flows and rechecks the reference. Changing
the demand, pump command or active valve configuration ends reuse.

## Reading the results

| File in the batch | What to check |
| --- | --- |
| `batch_summary.json` | Completion, errors and the hydraulic pass flag for full-duration checks |
| `<case>/waiting_time.csv` | Route from the last circulating node to each outlet, including the mixed section. One draw at 6 L/min and an initially hot-only mixer split give a 3 L budget for 30 s. |
| `<case>/<phase>/check_summary.json` | Pressure, velocity, flow, pump and reporting checks |
| `<case>/<phase>/temperature_summary.csv` | Whole-second extrema, temperatures at 60 and 120 s, and the range from 1,500 s onwards |
| `<case>/<phase>/delivered_temperatures.csv` | Arriving segments at the 38 flowing washbasin taps and showers during each draw, including peaks between reports |
| `<case>/<phase>/refined_intervals.csv` | Start time and number of substeps for each refined second |
| `<case>/<phase>/run/chunks/` | Time-resolved results and heat exchange for closer inspection |

The hydraulic checks include all accepted substeps and the terminal
snapshot. They cover pressure, velocity, control requests, delivered flow,
pump mismatch, solver warnings and reporting completeness. Check-valve
reverse flows and nodal residuals appear separately under
`diagnostic_counts` and `diagnostic_flow_extrema` in the phase summary.
Check the 30 s volume estimate and thermal criteria separately from the
hydraulic pass flag.

For the maximum-cold check, distinguish the first sample at or below 20 °C
from the time after which the temperature stays at or below 20 °C. In the
maximum-hot case, review upstream delivery at the six local mixers and the
recorded outlet temperatures relative to the 38 °C design setpoint. Counts use a numerical
tolerance of 0.000001 °C. A blank time indicates an unreached threshold
or an unavailable interval. An X case remains exploratory even when the
hydraulic checks pass.

In the delivered-water table, `above_s` gives total time above the
comparison temperature and `excess_Ks` integrates only the positive
difference. The school comparison remains 38 °C for controlled
outlets even if you change the mixer target. Full-cold
washbasin taps use 20 °C for the separate cool-down check. The 120 s
column indicates whether all arriving water from that time to the end of
the draw remained at or below 20 °C within tolerance. Blank cells are
inapplicable or unobserved. For circulation, review the last 300 seconds
at the pump inlet separately from the initial transient.

## Reproduce the school study checks

These checks describe the supplied designs and the original study loads.
Use the full 1,800 s phases. Each case needs all three completed phases,
1,801 one-second reports per phase, complete substep and arrival checks
and no unresolved pipe specification notes. For the reference inputs,
expect `completed` and `full_design_hydraulic_gate` in `batch_summary.json`
to be true and `errors` to be empty.
See the [design basis](../design_basis.md) for the pressure and
velocity criteria.

The batch hydraulic flag covers the hydraulic and reporting checks. To
reproduce the study decision, **also** apply the following comparisons to
each case. The filenames below are relative to that case's output folder.

| When | File and rows | Study comparison |
| --- | --- | --- |
| All seven designs | `waiting_time.csv`, B1–B12 and S1–S26 | Every `arrival_s` ≤ 30 s. The estimate uses the displaced volume from the last circulating node. |
| All seven, maximum cold | `max_cold/delivered_temperatures.csv`, B1–B12 | Each draw covers 1,800 s. Check `comparison_C` = 20, `at_or_below_by_120_s` true and `last_above_end_s` ≤ 120 s within numerical tolerance. |
| S0–S3, circulation only | `circulation_only/temperature_summary.csv` | `min_from_1500_s_C` ≥ 65 °C at `H0001` and ≥ 60 °C at `P_CIRC_IN`. Use the whole-second samples from 1,500 through 1,800 s inclusive. |
| S0–S3, maximum hot | `max_hot/temperature_summary.csv`, `HIN_TMV_LOCAL_1` through `HIN_TMV_LOCAL_6` | Every `C_at_60_s` ≥ 60 °C. This is the sample at 60 s, even if an earlier sample reached 60 °C. |

`H0001` is 0.50 m downstream of `TMV_CENTRAL`. Both nodes are
reported. Use `H0001` for the supply comparison. The return point is
upstream of the pump and the two return paths. The hot inlet checks
precede local mixing. S4X–S6X retain the same reports, with the hot
temperature comparisons treated as exploratory. S7X is an assessment
variant of S3 and has no separate feasibility batch.

The [Helsedirektoratet monitoring checklist](https://www.helsedirektoratet.no/veiledere/legionella/risikokartlegging-og-forebyggende-tiltak)
provides the basis for the reference tap, thermostatic mixer inlet and
return temperatures. The study checks cold water continuously from 120 s
to the end of the draw. The 65/60 °C supply and return pairing follows
[Walnum et al. (2021), Table 6-2](https://sintef.brage.unit.no/sintef-xmlui/bitstream/handle/11250/2766905/SFag%2B80.pdf).
The 30 s volume estimate adopts the upper end of
[SINTEF's comfort range](https://www.sintef.no/siste-nytt/2026/slik-gjennomforer-du-en-god-tilstandsanalyse-av-vatrom/).
It predicts front arrival. Read the delivered-water file for temperatures.

The study adopts a 38 °C setpoint ceiling for the group and individual
mixers during design checks. Review `peak_C`, `above_s` and `excess_Ks`
for controlled outlets separately. A setpoint cannot establish a maximum
delivered temperature. The [guidance to TEK17 § 15-5](https://www.dibk.no/regelverk/byggteknisk-forskrift-tek17/15/ii/15-5)
addresses temperature at the outlet and in the circulating system.
The selected monitoring locations and time windows give a limited
study comparison. They cannot establish whole-system compliance.

## Compact review

At the end, the script prints the path to `School_check_summary.zip` inside
the new batch. It contains the batch status, route estimates, circulation
snapshots, pressure and velocity extrema, mixer flow extrema and temperature
summaries. A short or interrupted run has incomplete review data. Inspect
the batch status and phase durations before interpreting the checks.


## Reading the wall and controller diagnostics

The school configuration enables separate stationary pipe walls. Water
parcels and walls start at the workbook's initial temperatures. The wall
stays in place as water moves, mixes or reverses. Both draws use the bulk
and wall temperatures in the generated circulation snapshot. The restart
creates one parcel per thermal section. The two links crossed by the
entrance boundaries in S2 through S6X each retain two bulk temperatures
and two wall temperatures. Other pipes retain one of each. The complete
moving parcel distribution is discarded at restart.

The review archive includes these diagnostics.

- `runtime.csv` lists solver elapsed time, process CPU time, worker peak
  working set in MiB, accepted and rejected heat substeps, maximum heat-step
  balance residual in J and maximum final wall to bulk temperature difference.
  Each worker's peak includes earlier phases in that process. Missing values
  indicate an unavailable memory counter. Use `worker_pool_wall_s` in
  `batch_summary.json` for elapsed time across the parallel design runs.
- `delivered_temperatures.csv` separates the peak segment from the maximum
  one-second time average. The peak segment volume uses the nominal fixture
  flow. `above_s` and `longest_above_s` use the comparison temperature for
  that fixture, while the two columns for 50 °C use a separate diagnostic band.
- `central_max_cold.csv` records the central valve at every accepted
  maximum-cold interval. Compare predicted and delivered means, endpoint
  temperatures, branch flows and interval durations.
- `mixer_peak_intervals.csv` associates each mixer peak with the arriving
  streams, requested and actual flows, and the time average at the mixer.
  A downstream shower receives the parcel later and heat exchange can change
  its temperature along the way.
- `shower_segments_over_40.csv` lists individual modelled shower segments
  above 40 °C. The 40 and 50 °C bands help locate events for inspection.
  Neither is an extra design criterion. Arrival times within a step describe
  the simulated movement of parcels. They do not measure the response time
  of a physical sensor or valve.
