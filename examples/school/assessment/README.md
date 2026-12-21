# Five-day assessment

The supplied assessment schedules demand at 44 demand points. The seven
cases have identical demand patterns, operating modes and target temperatures
at the outlets. The pump schedule and the central mixing and heater setpoints
can vary by case. Split washbasin draws use 25 °C. Other washbasin draws
are cold only. Showers request 38 °C. Unused outlets remain closed.

In `network_properties_assessment.xlsx`, edit draws and the circulation
pump command (`P_CIRC`) in `Patterns`, mixer targets in `Valves` and
heater settings in `Pipes`. A period with zero draw and zero pump demand
can occur in any case. Use `--cases S3 --validate` to check just that case.
The assessment does not read the feasibility workbook or require the
other cases to have identical schedules.

## Time origin and initial state

Time zero is **Thursday 06:00**. The assessment ends on Tuesday at 06:00
after 432,000 elapsed seconds. It includes 432,001 reporting instants.
The seven main cases take their initial bulk temperatures from their
assessment workbooks. S7X uses a separate bulk-temperature snapshot.
The initial wall temperature of each pipe equals its own initial bulk
water temperature. From the first heat step onwards each wall retains
a separate stationary temperature. The assessment starts independently
of the circulation snapshot generated during the design checks.
Those temperatures came from a previous weekday simulation. This is a
restart from link bulk temperatures. No additional warm-up is performed
and no previous indicator histories are imported.

## Control and reporting

During a draw, the controller can divide a second into five coupled steps
as described in the [feasibility protocol](../feasibility/README.md#controller-and-timing).
Exposure histories and energy totals advance over each accepted interval.
The map maxima for sampled link temperatures, water age and bulk histories
use the one-second report grid. Saved hydraulic states are snapshots.

### Radial heat exchange

For each coupled interval, THAPPS sums the energy crossing the outer
boundary of each pipe over its thermal sections and heat integration
steps. A positive result is a loss from the pipe to the surroundings.
A negative result is a gain. Water and pipe material can exchange heat
with each other without contributing to either total.

The signed energy in a one-second report covers the preceding second.
Suppose a pipe loses 7 J during one coupled interval and gains 3 J
during the next, both in that second. The signed report gives 4 J out.
The gross exchange is 10 J. The chunk index and the optional
`run/indicators/radial_reversals.csv` both record the cancelled 3 J.
THAPPS restores it once to each direction when reading the results.
These files are generated automatically. Keep them with the chunks.

## Temperature basis for the indicators

The fixed-location TWPE and TLRP use the estimated inner surface at the
water contact. At each accepted interval start, evaluate the two rates
separately at each contact temperature. Average each rate over the wetted
area of that link, then multiply by the interval duration. For a link of
constant internal diameter, each parcel’s fraction of the wetted area equals
its fraction of the water volume. Each thermal section stores one stationary
wall temperature. In the two links crossed by heat-trap entrance boundaries,
the solver uses the wall on the same side as the parcel. It derives an inner
surface temperature for each contact and combines all contact rates in the
original link result. It captures these rates before a new flow direction or
a stagnant interval can change the parcel layout. Initial surface, wall and
water temperatures coincide in these workbooks. An ideal heater retains its
prescribed temperature.

These are link averages. A fine water parcel does not create a finer wall
mesh. The log reduction field is an area-averaged thermal potential. It
does not quantify measured disinfection or a reduction in total organisms.
TWBE, the paired transported TLRP and peak water temperatures continue to
use water temperatures. Heat-only subdivisions do not resample indicators.

The primary fields in `indicator_pipe_map.csv` are `TWPE_s` and
`TLRP_location_log10`. Two extra fields, `TWPE_bulk_proxy_s` and
`TLRP_location_bulk_proxy_log10`, retain the original bulk-based totals
for each link. For a comparison apply each method's screen to its own
TLRP values. No wall time series is added to the chunks.

## Reproduce the temperature response

The supplied `INDICATORS` in [config.py](../config.py) use a composite
CTMI curve with minimum, optimum and maximum temperatures of 9.7, 38.5
and 48.3 °C. [Ortiz et al. (2026), Fig. 3](https://doi.org/10.1016/j.watres.2026.126280)
gives the lower and upper endpoints in different fits. The study uses
the midpoint of the reported 37–40 °C optimum range. This combination
is a study assumption.

| Temperature (°C) | Adopted time for 4 log₁₀ (min) | Rate (log₁₀/s) |
| ---: | ---: | ---: |
| 50 | 825 | 0.0000808081 |
| 55 | 50 | 0.00133333 |
| 60 | 5 | 0.0133333 |
| 70 | 0.61 | 0.109290 |

The [source study](https://doi.org/10.1371/journal.pone.0134726) reports
50 min at 55 °C in the Results text and 51 min in Table 4. The school
configuration uses 50 min. Calculate each rate as `4 / (60 × minutes)`
before rounding. Use the full-precision values in the configuration.

Between temperatures T₁ and T₂, let f = (T − T₁) / (T₂ − T₁).
The [indicator calculation](../../../thapps/indicators.py) interpolates the
logarithm of the rate. Equivalently, `r = r1**(1-f) * r2**f`. At 57.5 °C,
the rate is about 0.00421637 log₁₀/s. The rate is zero below 50 °C and
stays at its 70 °C value above 70 °C. At 60 °C for 75 s the increment
is 1 log₁₀. This response is separate from the linear interpolation of
fluid and material properties.

For the primary fixed-location indicators, apply each response to every
contact temperature before taking the wetted-area average. For transported
histories, apply it to the moving water. The hot-distribution screen uses
the fixed-location total and the full elapsed time, including periods of
no draw. Its threshold is a study choice.

## Procedure

From the repository root, verify the input files and run a short test.

```console
python examples/school/assessment/run.py --validate
python examples/school/assessment/run.py --duration 5 --workers 2
```

After reviewing the design checks, run all cases from the same revision.
The following command requests seven concurrent workers.

```console
python examples/school/assessment/run.py --workers 7
```

Use `--workers 1` for sequential execution or choose an intermediate
number. The [progress log](../README.md#reading-the-progress-log) shows
each case’s elapsed simulation time, percentage complete, water parcels,
links, parcels per link and estimated time remaining. Use `--cases S0 S1`
to restrict the batch to a subset.
The seven-case performance maps require one complete batch.

The default destination is a dated directory under `assessment/results/`.
The previous seven-case batch used about 210 GiB for chunks alone.
Allow 240 GiB free after feasibility, or 280 GiB with S7X, to cover the
other files and variation between runs. To choose another location, append
`--output-dir "D:\SchoolResults\assessment"` or another writable path.
Keep large chunks outside synced folders.

To request a cooperative stop, create an empty file named `STOP` inside
the dated directory or inside one case directory. Inspect `batch_status.json`
after all workers exit. Each case has its own `run/` folder containing
time-series chunks, indicators and a record of the input hashes.
Keep the complete batch for [map generation](../maps/README.md).
Use a separate, unchanged copy of the source for the entire batch and
its maps. The recorded checksums include all Python modules in `thapps/`,
including the dashboard. Make later development changes in another copy.

Each group prints its status path even if a worker stops. The status records
simulation completion separately from the creation of the share archive.
For a hydraulic and thermal run without indicators, set `INDICATORS["enabled"]`
to `False` in the school configuration. The archive then contains the batch
record, resolved link tables and metadata. The performance maps, sensitivity
analysis and contribution estimates require the indicators.

A successful run also prints the path to `School_assessment_review.zip`.
The ZIP contains the completion status, case metadata, indicator summaries
and per-link maps. The six radial heat layers in the interactive map need
the original chunks and any recorded within-step reversals. Keep those
files even after sharing the ZIP.

The school screen admits hot distribution links when cumulative
fixed-location TLRP divided by elapsed days is strictly below 4 log₁₀
per day. At 120 h the cutoff is 20 log₁₀. The summary reports the
screened maximum and its link separately from the unrestricted maximum.
At time zero or when no link qualifies, the screened peak is undefined.
The cold distribution maximum is unrestricted. Bulk exposure (TWBE)
and its paired treatment are diagnostics.

## Read a saved outlet time series

Open Python in the dated assessment directory containing the case folders.
The following example reads 60 reports across a chunk boundary from S3.
It requires the original chunks. THAPPS generates `run_summary.json`
when the run finishes.

```python
import json
from pathlib import Path
from thapps.results import read_result_table

folder = Path("S3") / "run"
record = json.loads((folder / "run_summary.json").read_text(encoding="utf-8"))
selection = dict(columns=["B2"], start_time_s=90, end_time_s=149)
temperature = read_result_table(folder, record, "Node Temperature (C)", **selection)
demand = read_result_table(folder, record, "Node Demand (L_min)", **selection)
outlet = temperature.join(demand, lsuffix="_C", rsuffix="_L_min")
print(outlet)
```

Times are seconds from Thursday at 06:00, including both limits. Choose
another interval by changing the limits. B2 is idle in this first example.
To examine water delivered during a draw, select a longer period and
keep only rows with a positive demand. For an upstream pipe use
`Link Temperature (C)` and the pipe ID from the INP.

## Optional S7X comparison

Compare S7X first with S6X. S7X retains scheduled circulation and
restores the heater targets to 70 °C and the central mixing target to
66 °C. A second comparison with S3 examines scheduled circulation at
these same setpoints. The network, setpoints, local controls and all
44 demand columns come from S3. Only the `P_CIRC` column comes from S6X. If you add role, domain or
velocity exceptions for S3 in the configuration, S7X inherits them. An
explicit S7X exception takes precedence and changes the comparison. Both input workbooks are recorded
by hash. The script checks the time index before applying the column in
memory. It leaves both workbooks intact.

The pump is enabled from 06:00 to 18:00 on Thursday, Friday and Monday.
These windows total 36 h during the 120 h assessment. The 2.8 L/min
command remains subject to demand compensation. The Friday evening stop
lasts 60 h. The first planned draw on each occupied day is at 07:00.

The Friday 06:00 bulk temperatures after one scheduled weekday at the
S7X settings initialise the water and pipe walls at Thursday 06:00.
The file `inputs/s7x/S7X_friday_0600_bulk.csv` contains 1,045 values,
including the source connector. The metadata record its hash. The
preparatory day contributes no age, exposure or energy to the five-day
results. If you change the operating conditions, regenerate the snapshot
for those conditions. S7X uses S3’s design checks. Intermittent operation
remains exploratory.

To include all eight, use the following command after the design checks.

```console
python examples/school/assessment/run.py --cases S0 S1 S2 S3 S4X S5X S6X S7X --workers 8
```

The seven primary cases retain a separate batch record.
The extra worker writes full chunks under `supplementary/S7X/run/chunks/`
and a separate `supplementary/School_S7X_review.zip` with its own status.
Place an empty file named `STOP` inside `supplementary/S7X/` to stop only
this worker. A `STOP` in the primary batch directory applies to all workers.

To run S7X separately, use `--cases S7X --workers 1` with a fresh output
directory. Running the seven together keeps their map inputs consistent.
Keep both sets of results together for comparison.

## Temperature distributions for sensitivity analysis

The school settings enable `surface_bins_per_C = 20`, which gives 0.05 °C
intervals. The generic default is zero (disabled). An enabled run writes
`run/indicators/surface_duration.npz` at finalisation. Keep this file together
with the individual indicator tables. Only complete runs should be compared.

Each row represents one physical link. Bins include the lower edge and
exclude the upper edge. At the start of each accepted coupled interval the
recorder takes a copy of each contact's temperature and wetted-area
fraction. It adds the duration times that fraction once when the interval is
accepted. For a pipe of constant internal diameter, the area fraction equals
the volume fraction. The ideal heater rows retain the prescribed temperature
and are labelled separately. The sum over bins for each row equals the run
duration within floating-point precision. The stored fields include

- `link_id`, `thermal_kind`, `edges_C`, `seconds` and `mean_C`
- `duration_s`, `complete`, `accepted_intervals`, `bins_per_C` and `schema`

Load the file with NumPy and `allow_pickle=False`. The `mean_C` array
contains the area-and-time-weighted average contact temperature within
each occupied bin. Empty bins have zero seconds. Ignore their temperatures.
For example, use a vectorised function to calculate equivalent contact
hours in a chosen interval with edges on the saved grid.

```python
from thapps.indicators import reweight_surface

hours = reweight_surface(
    "surface_duration.npz",
    lambda t: ((t >= 18) & (t < 19)) / 3600,
)
```

The result maps link IDs to integrals of the supplied temperature response.
A linear response within each bin is integrated exactly up to rounding.
Other responses are approximate. Check the sensitivity to bin width,
especially at thresholds. The primary TWPE and fixed-location TLRP remain
direct integrations over the actual temperatures at each contact.

This compact record discards chronology. It cannot recover the time of a
peak, the duration of consecutive events, or transported bulk histories.
Use it only for cumulative quantities whose rates depend on the current
local temperature alone. Changing a screening rule requires screening the
corresponding revised totals. Keep the primary map inputs unchanged.
