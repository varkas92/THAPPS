# THAPPS input workbooks

A network uses an EPANET INP file, a network-properties workbook, and a
physical-properties workbook. The network workbook has three data sheets named
`Pipes`, `Patterns`, and `Valves`. Put headers in the first row and use one
record per row. Additional sheets can document the model.

Use text for identifiers such as `NA` or `001`. Leave optional cells empty
when a value does not apply. Enter an explicit zero for a zero flow or a
bare pipe. Text such as `NA` in a numeric field is an error.

For Excel workbooks (`.xlsx`), THAPPS reads the saved result of each formula.
Recalculate and save the workbook after editing formulas or their inputs.
THAPPS reports the sheet and cell for an Excel error or a missing formula
result. It cannot detect whether a saved result is out of date.

## Identifiers and equipment

Match IDs exactly across the INP, workbook and run settings. Keep the same
capitalisation. An ID cannot contain whitespace or a semicolon. Format IDs
with leading zeros as text before entering them in a spreadsheet.

| Object | Network and workbook convention |
| --- | --- |
| Pipe | Each INP pipe has one matching ID in the Pipes sheet, including heater members and boundary or excluded links. |
| Demand point or controlled pump | Each flow column in Patterns identifies one junction or one pump. Avoid a name shared by a junction and a pump. |
| Mixer | Use the mixing node ID in the TMV column of Valves. Reserve `VH_` and `VC_` for its two inlet FCVs. A mixer ID must be distinct from all pattern IDs. |
| Heater | Set `element_type` to `heater` on each member in Pipes. Use the same group ID before the first double underscore. |
| Standalone valve | Define the valve in the INP. Leave it out of Pipes and the TMV list. Its device ID must avoid the reserved inlet prefixes. |
| Pipe check valve | Mark the pipe `CV` in the INP. Keep the pipe ID and full volume in Pipes. The second node is the valve end. |

For a network without mixers keep the Valves column headings and leave the
data rows empty. The [Valves](#valves) section describes the port connections.

### Heater groups and geometry

Choose a group identifier such as `StoreA`. The double underscore in a
member name separates the heater ID from a unique suffix. A single
underscore is part of the ID, so `Store_A__body` belongs to `Store_A`.
The heater ID itself cannot contain the double-underscore separator.

| INP pipe ID and Pipes row | From node | To node |
| --- | --- | --- |
| `StoreA__inlet` | `Feed` | `StoreA_bottom` |
| `StoreA__body` | `StoreA_bottom` | `StoreA_top` |
| `StoreA__outlet` | `StoreA_top` | `Delivery` |

The group name is `StoreA`. Use the full pipe IDs in the INP and the Pipes
sheet, including both underscores. The outer nodes are the connections
to the rest of the network.

```mermaid
flowchart TD
    feed["Feed"] -->|StoreA__inlet| bottom["StoreA_bottom"]
    bottom -->|StoreA__body| top["StoreA_top"]
    top -->|StoreA__outlet| delivery["Delivery"]
```

Use one underscore before the exact lower-case endings `_bottom` and
`_top` on the two reference nodes. Both nodes must belong to the group,
with the top at a higher elevation. The member suffixes in the table are
examples. Additional members can describe a split body or a side connection.
All members must form one connected tree and share the same `heater_T`.
THAPPS sums the water volumes of the members. The equivalent cylinder
uses that volume and the height between the reference nodes.

A single heater pipe with no double underscore can use its own endpoints
to define the height. A flat single pipe has no vertical envelope to draw.
When using a group ID in `reset_outlets`, choose an outer node incident
to exactly one group member. An explicit link ID takes precedence.

### Check the usable water volume

The [interactive heater example](interactive/mixers_and_heaters.html#heat)
shows how five member volumes add up in one of the school heaters.

Start with the usable water volume specified for the heater. The nominal
capacity printed on the casing may differ. Calculate the modelled volume
of **each heater separately** from its member links. Count every body
section and every inlet, outlet or return connection that belongs to the
heater once. Exclude ordinary pipes upstream, downstream and between heaters.

For internal diameter `D` in metres and INP length `L` in metres, the
water volume of one member in litres is `1,000 × π × D² × L / 4`.
Use the physical INP lengths and internal diameters. Distances measured
on the drawing and outside diameters do not enter this calculation.

For example, a 200 L heater with 2 L in its connection links needs 198 L
in its body. If the equivalent body is 1.5 m long, its internal diameter
is `√(4 × 0.198 / (π × 1.5))`, approximately 0.410 m. Retain sufficient
precision in the INP. A split body uses the combined volume of its sections.
See the [school example](../examples/school/README.md#check-the-school-heaters)
for a heater with a return connection.

To check the volumes before simulating, insert this block after
[`load_model`](#run-your-own-network) and before `model.run`. WNTR supplies
both dimensions in metres. The printed values come from the model.
Compare them with the equipment data. THAPPS has no independent value
for the actual usable capacity and requires no extra workbook column.

```python
from collections import defaultdict
from math import pi
from thapps.inputs import heater_group

litres = defaultdict(float)
for link_id, pipe in model.network.pipes():
    if model.inputs.pipes.at[link_id, "element_type"] == "heater":
        litres[heater_group(link_id)] += 1000 * pi * pipe.diameter**2 * pipe.length / 4
for heater_id, volume in sorted(litres.items()):
    print(f"{heater_id}  {volume:.3f} L")
```

Water volume governs the amount of water held and displaced. Check
pressure loss separately where it matters. EPANET uses link dimensions,
roughness and local losses, so two representations with equal volume can
give different pressure drops. Use the intended connections and check the
pressure drop at the design flow against equipment data where available.
The equivalent body diameter and its calculated velocity describe the
model representation. They need not match conditions inside a real vessel.

The model assumes a perfectly insulated heater casing. Energy supplied to
the water includes heating the inflow and the thermostat response to net
axial exchange through the connections. Without flow, only that exchange
contributes. Separate connecting pipes retain their own radial heat losses.

## Pipes

Use the exact INP link IDs. Include physical pipes, heater links and any
hydraulic source connectors. Pump and flow-control valve IDs go in their
respective network controls and patterns.

| Header | Value |
| --- | --- |
| `ID` | INP pipe-link ID |
| `room_T (°C)` | Ambient temperature |
| `initial_T (°C)` | Initial bulk-water temperature |
| `pipe_material` | Use `cu` or `copper` for copper, `pex` for PEX, or a custom table prefix. Numeric codes 0 and 1 also select copper and PEX respectively. |
| `e_pipe (mm)` | Pipe-wall thickness |
| `k_insulator (W/(m*K))` | Insulation conductivity |
| `e_insulator (mm)` | Insulation thickness. Use zero for bare pipe. |
| `k_wall (W/(m*K))` | Surrounding material conductivity when applicable |
| `z_wall (mm)` | Surrounding material depth when applicable |
| `element_type` | `pipe`, `heater`, `boundary`, or `excluded` |
| `heater_T (°C)` | Prescribed temperature for a heater link |
| `source_T (°C)` | Prescribed temperature for a source boundary |
| `insulation_product`, `notes` | Optional input annotations |

Ordinary pipes require positive wall thickness. Positive insulation or
surrounding material thickness requires a positive conductivity. Boundary and
excluded links allow blank ambient and initial temperatures.

Use `pipe_material` and `e_pipe` to describe the pipe wall itself. The columns
`k_wall` and `z_wall` describe material surrounding the installed pipe.

### Starting temperatures

For an ordinary pipe, enter `initial_T (°C)` for the bulk water and
`room_T (°C)` for the surroundings. THAPPS uses each pipe's own
`initial_T` to initialise the water, the stationary wall when enabled,
and the first estimates of both surface temperatures. Heater and source
links use their specified temperatures.

THAPPS calculates the wetted and exposed surface temperatures internally.
For an insulated pipe, the exposed surface is on the outside of the
insulation. Neither surface needs a workbook column. A saved thermal
snapshot can restore different water and wall temperatures automatically.

A virtual source connector imposes its `source_T` at the downstream
junction in place of the default reservoir temperature. The thermal
model groups nodes connected only by zero-volume components. Assigning
two different source temperatures to one such group is ambiguous and
raises an error naming both connectors. Use the physical inlet pipes
between distinct supplies and their mixing junction. The hydraulic
model also requires each virtual source to have a dedicated reservoir
and its own physical boundary junction.

## Patterns

Use `Time (s), flows in L/min` as the first header, followed by the demand-node
and pump IDs. Times start at zero and increase strictly. Use explicit zeros
when there is no demand or pump request. The solver holds the previous
scheduled value between timestamps and converts flows to cubic metres per
second internally. The final row remains in force to the end of the run.
Add an explicit zero at the end of a draw. A short draw entirely between
two sampling times can be missed.

For a coupled run, THAPPS replaces the INP junction demands on its working
copy with requests from this sheet. Give each requested junction or pump
a distinct column ID. Keep a column of zeros for a connected outlet that
remains unused. Its presence tells the classifier that the pipe still
serves a demand point.

### Pump commands and INP patterns

A pump column gives the requested flow in L/min. At each hydraulic solve,
a zero **effective** request closes that pump. A positive request starts
it at the relative speed specified by the INP. A circulation controller
can reduce the request before the hydraulic solve. EPANET determines
the delivered flow from the pump curve and the rest of the network.

For example, with `SPEED 0.75` and a pump column containing 2, 0 and
4 L/min, the three speed commands are 0.75, 0 and 0.75. If you want to
control the speed through an INP pattern, leave that pump out of the
workbook schedule and use a model that does not require a workbook
command for that pump. The workbook takes precedence for listed pumps.

Reservoir head patterns and pump speed patterns retained from the INP
use the INP pattern interval and start offset. A pattern change between
workbook samples can shorten a hydraulic step. The workbook demand stays
at its last sampled value until the next sample.

## Valves

Use `TMV`, `target_T (°C)`, `supplies`, and `mode`. The TMV names identify the
mixing nodes and the corresponding FCVs use the `VH_` and `VC_` prefixes.
For example, a mixer named `MixEast` uses `VH_MixEast` for Hot and
`VC_MixEast` for Cold. The mixer name itself needs no prefix. Use a unique
physical pipe immediately upstream of each port, allowing intervening
zero-volume connections with no branching. Each FCV must lead to the named
mixing node directly or through unbranched pipe sections.

List immediate child mixers, direct demands and any associated pump in
`supplies`. Separate IDs with a semicolon in a single cell. In `automatic`
mode enter a numeric target. In `full_hot` or `full_cold` the selected port
supplies the entire request and the target may be blank.

### One parent mixer and one child

Open the [interactive mixer diagram](interactive/mixers_and_heaters.html#basic)
in a browser and change the tap draw. The diagram and workbook cells
update together. Download the HTML file first if you are viewing the source online.

A child TMV is a mixer whose **hot inlet** is fed by another mixer.
In this example `MixEast` supplies a shower directly and the hot inlet of
`TapMix`. The tap receives its water through `TapMix`. Both mixers have
their own cold inlets. The arrows show the flow paths. Pipe segments
between devices are omitted for clarity.

```mermaid
flowchart TD
    hot["Hot supply"] -->|VH_MixEast| east["MixEast"]
    cold["Cold supply"] -->|VC_MixEast| east
    east -->|Direct draw| shower["Shower"]
    east -->|VH_TapMix| tap["TapMix"]
    cold -->|VC_TapMix| tap
    tap --> outlet["Tap"]
```

Enter these two rows on **Valves**. The two cells under `supplies` are
the complete lists for this example.

| TMV | target_T (°C) | supplies | mode |
| --- | ---: | --- | --- |
| `MixEast` | 38 | `TapMix;Shower` | `automatic` |
| `TapMix` | 25 | `Tap` | `automatic` |

Enter the draws on **Patterns**. Only the demand nodes need columns in
this example. Each draw lasts 10 seconds.

| Time (s), flows in L/min | Shower | Tap |
| ---: | ---: | ---: |
| 0 | 8 | 6 |
| 10 | 0 | 0 |

**Read the diagram downwards to write the lists. Work upwards to check
the requests.** Suppose water reaches `TapMix` at 38 °C on the hot side
and 12 °C on the cold side. With equal volumetric heat capacities, the
hot fraction for a 25 °C target is `(25 − 12) / (38 − 12) = 0.5`.
The 6 L/min tap draw therefore needs 3 L/min through `VH_TapMix` and
3 L/min through `VC_TapMix`. The requested flow from `MixEast` is
**8 + 3 = 11 L/min**. The other 3 L/min comes from the cold supply.
The split changes with the inlet temperatures. EPANET determines the
delivered flows.

| What the parent supplies | ID to enter in its `supplies` cell | Contribution to its request |
| --- | --- | --- |
| Direct outlet | Demand node ID from Patterns | Full scheduled draw |
| Hot inlet of a child mixer | Child's mixing node ID from Valves | Child's requested hot flow |
| Circulation loop | Pump ID from Patterns | Circulation request after applying the chosen pump control |

List `Tap` only under `TapMix`. Using `TapMix;Shower;Tap` in the
parent row gives the tap two parents. The reader rejects duplicate
entries, multiple parents, unknown IDs and circular dependencies. A
physically incorrect assignment can still use valid IDs, so compare the
lists with the INP. A cold-only outlet fed directly by the cold main
belongs in Patterns and has no mixer parent.

For a larger network see [the school mixer hierarchy](../examples/school/README.md#trace-a-school-mixer).

### Standalone valves and positions

EPANET retains the valve type, status, setting and head loss. The thermal
model assigns a valve no pipe length, water volume or heat storage. Place
its two nodes at the same plan coordinates and elevation when they represent
one physical point. A visible separation can be intentional in a schematic.
The input check warns about separated endpoints and leaves the network
unchanged. If that separation represents a real water path, model the path
with a physical pipe and keep the valve at its intended location.

Standalone valves have no TMV temperature target or computed hot/cold split.
The ordinary hydraulic solution still determines the flow. Cold restart and
isolated-reference modes require explicit settings for every FCV. The
special pressure recovery routine supports FCVs only. Thermal buoyancy
accounts for closure of FCVs and pipe check valves. Other zero-volume
valve types currently remain connected for buoyancy even when hydraulically
closed. Check this limitation before using them to model thermal isolation.

### Reading mixer results

The controller requests a flow for each inlet. In `single_regulated` mode,
a mixer supplying a fixture normally leaves one inlet fully open. The
other inlet regulates its share. A zero request closes that port. When
a running circulation pump depends on a mixer, both positive inlet
requests remain regulating commands to control the total loop flow.

For example, suppose a mixer requests 4 L/min from its hot inlet and
2 L/min from its cold inlet. If the hot inlet is fully open and the cold
one regulates, a successful split can have these results.

| Inlet | Requested flow (L/min) | Status | FCV setting (L/min) | Delivered flow (L/min) |
| --- | ---: | --- | ---: | ---: |
| Hot | 4 | OPEN | 0 | 4 |
| Cold | 2 | ACTIVE | 2 | 2 |

An explicitly open port has no active setting, so a zero in
`fcv_setting_l_min` can accompany a positive flow. Read `link_flow_l_min`
and `link_status` together. The thermal solver uses the delivered flows.
If a valve cannot deliver the requested flow, EPANET can return a warning
and the achieved flow can differ from the request.

During inlet selection, THAPPS may temporarily open both inlets to determine
which one should regulate. Those trial flows never enter thermal transport.
If EPANET reports warning 5 and the alternative inlet has already been
tried, `single_regulated` can revisit that choice once at the same hydraulic
time. The inlet requests, fixture demands and pump settings stay fixed.
The existing limit on native restarts still applies. The retry requires a
network that can resume without losing tank, pattern or control history.

THAPPS accepts the retry when EPANET returns without a warning. If the
retry fails, the original balanced solution and its warning remain
available to the existing recovery procedure. In `run_summary.json`,
`coupled.tmv_fcv_control_statistics` records `warning5_retries`,
`warning5_recoveries` and up to ten `warning5_examples`. The final
warning counts describe the states used for transport. Additional
pressure and flow diagnostics do not trigger this retry.

With ordered-volume control, a row in `TMV History (SI)` describes the
decision at the report instant. Read `tmv_substeps_next_interval` in
`Diagnostics (SI)` at the same time. For a one-second interval divided
into five parts, the row represents the first 0.2 s decision. It cannot
establish an average over all five decisions. The final snapshot uses
endpoint temperatures and has no following interval.

The endpoint is the parcel next to the FCV on its upstream pipe. For a
positive automatic inlet request the sampled temperature uses the selected
upstream volume weighted by volumetric heat capacity. The predicted mixture
uses both requested flows and the corresponding heat capacities. The
temperature of the mixing node can differ. An idle mixer has no delivered
mixture. A forced port follows the selected mode independently of temperature.

### Axial heat exchange at a valve

In coupled runs, THAPPS uses valve statuses from the hydraulic solution
at the start of each interval. A closed flow-control valve (FCV) blocks
buoyancy exchange through the valve. An open bypass can still connect
the pipe ends.

For a pipe marked `CV` in the INP, THAPPS places the check valve seat at
the second node in the pipe definition. The entire pipe retains its water
volume and wall heat capacity. A closed seat blocks buoyancy exchange
only between that pipe end and the junction. Exchange can continue inside
the pipe, at its first node and between other branches at the junction.
To model a seat partway along a pipe, split the physical pipe there in
the INP and mark only the upstream part `CV`.

For both types, the model retains axial conduction through the water and
pipe material as an approximation. Zero flow alone leaves the usual
buoyancy criteria in effect. No extra workbook field is needed.

When calling `advance_thermal_interval` or `advance_heat_exchange`
directly, pass the current mapping of link IDs to statuses as
`link_status`. A status of `"CLOSED"` or numeric `0` indicates closure.
With no status for an FCV or CV, the thermal calculation treats that connection
as open for buoyancy in that interval. For saved hydraulic results,
`get_temp_dics` uses the most recent status at or before the interval start
when the status table is available.

## Physical properties

Use one table per property in the separate physical-properties workbook.
Label the first two columns with the temperature and property names.
Enter at least two rows in order of strictly increasing temperature [°C].
Give numeric values in SI units. THAPPS interpolates linearly and uses
the endpoint values outside the tabulated range.

| Medium | Required sheet names |
| --- | --- |
| Water | `w_rho`, `w_cp`, `w_k`, `w_mu`, `w_beta` |
| Air | `a_rho`, `a_cp`, `a_k`, `a_mu` |
| Each pipe material | Material prefix followed by `_rho`, `_cp` and `_k`. Copper uses `cu_rho`, `cu_cp` and `cu_k`. |

The suffixes denote density [kg/m³], specific heat capacity [J/(kg K)],
thermal conductivity [W/(m K)], dynamic viscosity [Pa s] and volumetric
expansion coefficient [1/K], respectively.

See the [school input files](../examples/school/inputs) for a complete model
and the [school README](../examples/school/README.md) for validation and run commands.

## Run your own network

Prepare an INP file, a network-properties workbook and a physical-properties
workbook. For networks without mixers, keep the headers in `Valves` and
leave the data rows empty. For networks with mixers, match the port IDs and
the supplied demand points to the INP.

Use `load_model` to prepare the network. The following example assumes
that the three files are in an `inputs` folder and the source temperature
is defined in the boundary rows of the workbook.

```python
from pathlib import Path
from thapps.coupled import load_model

folder = Path("inputs")
model = load_model(
    folder / "network.inp",
    folder / "network_properties.xlsx",
    folder / "physical_properties.xlsx",
)
results = model.run(duration_s=1800, time_step_s=1)
```

For a model without a common boundary value, pass the reservoir temperature
to `load_model`, for example `source_temperature_C=7`. A separate
`initial_temperatures` argument is available for a saved thermal snapshot.
By default the starting temperatures come from the workbook.

A snapshot CSV gives `ID` and `initial_T_C` for every ordinary pipe, heater
and boundary. Include `initial_pipe_wall_T_C` to restore the wall separately.
The snapshot initialises temperatures only. Parcel histories, water age
and cumulative indicators start afresh.

The school circulation snapshot automatically saves five additional
fields for a pipe divided by a buoyancy entry boundary. They are
`initial_entry_fraction`, `initial_entry_T_C`, `initial_entry_wall_T_C`,
`initial_remainder_T_C` and `initial_remainder_wall_T_C`. The entry
is the upper portion in either INP direction. Leave all five blank
for ordinary pipes. A snapshot with none of these columns starts both
parts from their common pipe temperatures. These fields belong to the
generated snapshot and require no new workbook columns.

For a longer calculation, replace the final line above with the following
call. Choose an unused directory for each run.

```python
results = model.run(duration_s=1800, time_step_s=1, output_dir="results/trial_01")
```

This writes chunks, CSV exports and metadata. Load the model again for
each independent run. Scripts that already construct a WNTR network,
parsed inputs and interpolators can call `thapps.coupled.run_coupled`
directly. Both interfaces use the same coupled solver.

### Read saved time series

Use `thapps.results.read_result_table` to extract one table from an
existing run without loading the model again. Read `run_summary.json`
from the output folder and pass it as the run record. Supply one ID or
a list of IDs in `columns`. The [school example](../examples/school/assessment/README.md#read-a-saved-outlet-time-series)
shows how to extract an outlet temperature and the corresponding demand.

The same selection works for Excel, CSV and compressed chunks. If both
formats exist, the reader uses CSV. For a time series, the limits are
elapsed seconds and include both endpoints. The reader returns saved
reports within those limits, without interpolation. Omit either limit to
read up to that end of the series. Use `group="heat"` for heat tables.

When the simulation records detailed mixer intervals, `TMV Stream History (SI)`
uses the interval start time. The `end_time_s` column gives its end.
The regular `TMV History (SI)` table uses the hydraulic report time.

For a short interval covering the whole network, use
`results.read_window(start_time_s, end_time_s)` on the object returned
by a streamed run. This loads hydraulic, temperature, control and heat
histories together. Keep the output folder intact. If a required table
is missing or the timestamps disagree, check the original run files
before using that window.

### Open an offline dashboard

Take a completed, streamed run with indicators, inner-surface treatment
and one-second reports. Keep the original network and result folder,
including the heat files, together. Replace the sample label, folder
and INP with the ones for your run.

```console
python -m thapps.dashboard --case East results/run inputs/network.inp --dashboard --output results/East.html
```

1. Open `East.html` in a current desktop browser. **Max** covers the full
   simulation. **All** follows the selected report. Pick a pipe and
   choose **Plot time series**. The same colour identifies it across
   all active variables.
2. For a longer run, select **Open history** and choose the matching
   `East.thapps` file. It contains the dashboard variables for every saved
   second. The browser reads the selected blocks locally. A mismatched
   file or block produces a warning. After reopening the page, select the
   file again. If the run fits in the HTML there is no companion file.
3. Choose **Time controls**. Preview a start time and duration, then
   select **Apply**. At a one-second reporting interval, a 300 s plot
   starting at 08:00:00 includes 08:00:00 through 08:04:59. A shorter
   remaining period ends at the last report. The main slider moves the
   map and charts together while preserving the chosen duration.
4. Use **TWPE tools** for a different fixed-location TLRP threshold.
   If a surface temperature distribution was recorded, changing the CTMI
   temperatures reweights that distribution. The alternative TWPE is an
   estimate based on the occupied bins. The original layer remains
   available. An alternative CTMI curve leaves the stored TLRP unchanged.
   The distribution does not contain the time order of temperatures.

The duration control limits the number of displayed reports and the
combined number of plotted values. Its suggested shorter duration keeps
the selected start. The default export uses up to 360 one-second reports
per block, with a smaller bound for wide networks. The viewer reads at
most two adjacent blocks for a request across a boundary. On the command
line, `--block-reports` sets a different upper bound. Larger blocks
increase startup and memory costs. The time axis still reaches the final
report after connecting the history.

#### System flows and volumes

To include a system table under **Heaters**, add
`--heater-boundaries boundaries.json` to the dashboard command.
The school map builder supplies the boundary definitions automatically.
For another network, replace the example IDs with physical links at
each boundary. Omit boundaries that do not apply.

```json
{
  "fresh": {"SupplyEast": 1, "SupplyWest": -1},
  "bypass": {"BypassBeforeReturn": 1},
  "outlet": {"LastHeaterOutlet": 1},
  "distribution": {"MixedSupply": 1}
}
```

Use 1 for the reference direction of the link and −1 for the opposite
direction. Count parallel feeds once each, and take a single cross-section
through heaters in series. Choose disjoint fresh and bypass feeds upstream
of all return junctions. Their sum gives the combined fresh-water supply.
The outlet and the distribution inlet can each carry recirculated water.
Their flows are reported separately.

The table shows signed hydraulic flows at the selected second. Each
one-second rate in L/min contributes its value divided by 60 in litres to
the following interval. The volume at time zero is zero and the final
flow sample adds no further volume. These are estimates from saved reports.
They do not resolve substeps within a reporting second. A CSV export
includes link IDs, signed rates and net volumes for the displayed window.

#### Valve histories

Under **Valves**, select a mixer by its input ID. Entering either inlet ID
also selects the pair. For example, entering `VH_MixEast` adds both
`VH_MixEast` and `VC_MixEast`. A click on either legend entry removes both.
One mixer adds two series for each selected variable. **Actual flow**
is selected initially. Enable **Requested flow** or **Valve status** to
investigate a control decision. Individual valves outside a mixer and
pipe check valves remain separate.

Hover over either inlet curve to read the pair. The temperature beside each
flow is the controller sample for the requested volume, where available.
The bottom row shows the sum of the two requests before rounding and the
target for a mixer under automatic control. Open **TMV inputs** to compare
the controller samples, upstream endpoints and predicted mix.

A valve report describes the first decision in that reporting second.
Additional decisions during numerical refinement require the original
interval records if saved. Keep the source results for other analyses.
The compact viewer covers pipe temperatures, hydraulic and heat variables,
demand nodes and equipment. Indicator histories depend on what the run
recorded. The exporter uses the whole-run indicator table for age, TWPE,
TWBE and fixed-location TLRP. The TWBE tooltips retain the paired TLRP
at the respective peaks.

### Inspect a network window

For a streamed run, select a short interval for the live dashboard. Run
the following in the same Python session as the streamed example above.

```python
from thapps.dashboard import create_dashboard_app, run_dashboard
from thapps.temperature import get_network_data

window = results.for_plotting("Trial", start_time_s=0, end_time_s=60)
scale = results.summary["numerical_options"]["thermal"]["orientation_map_units_per_metre"]
drawing = get_network_data(results.network, map_units_per_metre=scale)
app = create_dashboard_app(
    data=drawing,
    results_dic=[window],
    duration=results.summary["duration_s"],
    time_step=results.summary["time_step_s"],
)
run_dashboard(app)
```

For a short in-memory run, use `results.for_plotting("Trial")`. The viewer
plots water temperatures, pressure head, demand and link flow. The grey
points show maxima among the loaded reports. Previous and Next move between
actual report times, including a shortened final interval. To compare runs
in one viewer, use the same network, report times and a distinct label for
each run. The optional `pressure_requirements_m` maps fixture IDs to
required heads. The table assesses only active draws with a supplied limit.

The plot uses the demand points in the workbook, including unused outlets.
Earlier runs without saved fixture IDs fall back to nonzero INP base demands.
A virtual source symbol sits at its inlet elevation. The imposed head
appears in the tooltip. Use `include_virtual_boundary=False` in
`get_network_data` to hide virtual connectors. For an ordinary reservoir
the viewer uses its base head as the reference free-surface elevation.
Plan vertices have no recorded elevation. For display, the viewer interpolates
elevation along the drawn path between the two endpoints.

The streamed plotting window reads hydraulic and temperature histories.
Use `read_window` for heat accounts and control diagnostics. For a
self-contained file with selected time series, see the
[HTML export example](../examples/school/maps/README.md#add-time-series-to-a-single-case-map).

### Heat exchange results

Use the heat recorded during the simulation. A history of bulk water
temperatures and flows alone cannot recover the heat stored in the pipe
wall or the energy supplied by the heaters.

For the in-memory example above, export the recorded heat to Excel with
the following calls.

```python
from thapps.heat_loss import build_coupled_heat_loss_tables, export_heat_loss_tables

tables = build_coupled_heat_loss_tables(results)
export_heat_loss_tables(tables, "trial_01")
```

For streamed results, use `results.read_window(0, 60)` in place of
`results` in the table builder to export the first minute. A window
includes both endpoint reports. Each heat record covers the interval
ending at its timestamp. Only the report at simulation time zero has
no preceding interval. For example, with one-second reports, select
seconds 61 through 120 to export the second minute without counting
the interval ending at 60 s twice.

The workbook reports heat loss to the surroundings and heat gain from
the surroundings as positive magnitudes. Net radial heat out equals
loss minus gain. The heater input comes from the individual heaters'
energy records. It is zero in a network without heaters.

Scripts that already hold the full heat dictionary can use
`build_heat_loss_tables(q_dics, duration, time_step)` or
`export_heat_loss_results(q_dics, network_name, duration, time_step)`.
Both now use the coupled workbook headings, including
`Explicit heater input (J)` in the interval totals and `Total (kJ)` in
the summary. The dictionary must cover the entire run from time zero.
Use the timestamped result object for a selected window.

### Hydraulic settings and diagnostics

Use Darcy–Weisbach (`HEADLOSS D-W`) in the INP for a coupled calculation.
Specify absolute roughness in the units for the INP flow convention.
For example, for L/s enter 0.0015 mm as `0.0015` in the roughness column.
WNTR converts that value to 0.0000015 m internally.

The hydraulic solver can report a warning and still return finite flows
and heads. THAPPS records these warnings and uses the delivered flows.
The diagnostic tolerances for pressure, flow and balance do not trigger
a fresh solve. A missing numerical result such as NaN or infinity cannot
be used in a heat balance. THAPPS identifies the affected quantities and
IDs and records the original EPANET code, including zero.

The default is to stop on a non-finite result. If the existing
`hydraulic_failure_recovery="cold_restart_once"` option is enabled, THAPPS
can repeat the solve at the same physical time with the same requests in
a fresh EPANET project. A second non-finite result stops that attempt.
The restart limit per physical time still applies. This option requires
a network without free-surface tanks, native controls or rules, variable
source heads or retained native pump speed patterns.

### Pressure reference for an isolated circulation loop

When a check valve separates a running loop from its supply, the loop
can retain circulation without drawing water from the source. If the
full network fails to solve, `hydraulic_isolated_reference="source_equilibrium"`
can recover a loop with no fixture withdrawal. This option requires
`zero_fcv_mode="closed"` and a command for each pump during recovery.

The procedure solves any external draw from the real supply. It retains
the current pump commands and open or regulating inlet states. The
reservoir row of `node_demand_l_min` is negative for water supplied.
The reference inside the loop sets a pressure level. It cannot serve
an outlet. THAPPS checks continuity, reference exchange, valve losses and
the head differences across closed check valves before accepting the
reconstruction. Where several inlets feed one contact, the highest
upstream head sets the lower bound there.

Treat absolute pressure in the isolated loop as an estimate. THAPPS
does not model expansion or trapped pressure. Under the default
restart-first policy with cold restart enabled, reuse during unchanged
circulation retains the reference location and checks a new solution
for each split. A fixture draw, pump command change or change in the
active ports returns control to the full network.

## Functional classification

A basic run uses the network and the two workbooks. To review the
classification before running the solver, use the loaded model.

```python
from thapps.inputs import classify_network

zones = classify_network(model.network, model.inputs)
print(zones.unresolved)
zones.require_complete()
print(zones.domains, zones.reset_outlets)
```

The classifier follows paths from the reservoir, heater outlets, pump
outlets and mixers to the corresponding demands, equipment ports and
mixer inlets. Check valves restrict the direction. Ordinary pipe IDs and
digitisation order do not determine the flow direction. A demand point
remains part of the network even when every scheduled draw is zero.
For example, a pipe that feeds a direct cold draw at a heater inlet
belongs to cold-water distribution. A dedicated heater feed belongs to
production. The flow requested at one instant does not change this boundary.

The defaults assume radial pipe sections between equipment, cold supply
from the reservoir, through-flow heaters with declared inlet and outlet
directions, and recirculation pumps. A mixer serving one demand point
directly is taken to be a terminal mixer. Review these conventions for
each project. Pass `terminal_mixers` or `return_pumps` as explicit sets of
IDs where appropriate. Meshed sections, unreachable pipes and conflicting
roles require review. Resolve them with a `role_overrides` dictionary
keyed by pipe ID or supply an independent domain map. The recognised
roles are listed in `thapps.inputs.ROLE_DOMAINS`. A `domain_overrides`
dictionary changes the reporting boundary while retaining the role.

When enabled indicator options omit `domains`, the coupled runner infers
them and supplies the detected heater outlets unless `reset_outlets` is
already present. For a customised classification, pass `domains=zones.domains`
and the desired `reset_outlets` in the indicator options. A run without
indicators needs no classification. Velocity and pressure limits are
project choices. The [school case functions](../examples/school/school_example_utilities/cases.py)
illustrate how to assign them from the inferred roles and pipe materials.

## Drawing scale and pipe inclination

Use a drawing with a uniform horizontal scale. Set
`orientation_map_units_per_metre` on `thapps.temperature.ThermalOptions`
and pass the options to `model.run` as `thermal_options`. The default is
`1` for plan coordinates in metres. Use `100` for centimetres or `1000`
for millimetres. The [school configuration](../examples/school/config.py)
shows how to set the scale for both workflows.

THAPPS divides the horizontal distance between each pair of endpoints
by this scale before comparing it with the elevation difference in
metres. The scale applies to both plan axes. Elevation and hydraulic
pipe length retain their values in metres. Inclined-run groups are
optional for calculating angles. They describe continuous sections
for the buoyancy model. For a schematic drawing, supply physically
scaled coordinates before interpreting the calculated inclinations.

The solver computes each pipe angle separately. To let multiple straight
inclined cells share one length for buoyancy, derive the groups before
the run using the same plan scale as the thermal model.

```python
from thapps.temperature import ThermalOptions, detect_inclined_runs

scale = 1.0  # Set this to the number of plan units per metre.
lengths, runs = detect_inclined_runs(model.network, model.inputs, plan_units_per_metre=scale)
options = ThermalOptions(
    orientation_map_units_per_metre=scale,
    inclined_run_length_m_by_link=lengths,
    buoyancy_entry_zone_runs=runs,
    buoyancy_entry_zone_mode="volume",
    integration_method="implicit",
    separate_pipe_wall=True,
    implicit_step_control="equilibrium_scaled",
)
```

Pass `thermal_options=options` to `model.run`. The detector follows aligned
sections of constant internal diameter downhill. Tees, equipment, draws,
changes in internal diameter and bends separate runs. Single inclined links
retain their own length. To apply the entrance rule to a single link, supply
its length and a one-link group starting at the upper node.

In `volume` mode, the entrance ends where the pipe centreline has fallen by
one internal diameter from the upper end. If the boundary lies inside a
pipe, THAPPS keeps separate water and wall states on each side. Only a
portion within the transport tolerance of an endpoint (1e-15 m³ plus 1e-10
times the pipe volume) is rounded to that endpoint. This mode uses separate
stationary walls and implicit heat exchange. With `equilibrium_scaled`,
timestep control groups both parts by their original pipe, separately for
water and wall. The default `exact` mode requires a mesh boundary at the
cutoff when a run crosses it. The older `whole_cell` mode includes the
entire crossing link.

A flow reversal changes which end supplies the water. The thermal boundary
and both wall stores stay at their original positions. THAPPS assigns
the water age and transported history to the parcels on each side before
merging similar temperatures in flow order. Temperature, age and history
use the same transit times and retained volumes. At an exact flush, the
solver accounts for floating-point round-off at the ends of the retained
interval. No additional workbook fields or hydraulic nodes are needed.

### Straight pipe sections

At initialisation, THAPPS determines the length of each straight pipe
section from the network and the Pipes sheet. No new input column is
needed. Plan coordinates and elevations establish the three-dimensional
direction. Lengths are the sums of the physical lengths in the INP file.
Splitting a straight pipe into shorter links therefore preserves its length
for the water-side heat transfer correlations.

At a two-link junction, a turn of **up to and including 1°** counts as
straight. Each link must also lie within 1° of the section's end-to-end
direction. This second test prevents a succession of small turns from
hiding a larger bend. Reversing the start and end of an ordinary link
does not change the test. A straight union can carry a minor loss.

A section ends at a branch, a draw or emitter, equipment, a check-valve
outlet, or a change in internal diameter, pipe material or wall thickness.
Pass the scheduled demand nodes even when their current draw is zero. The
coupled model does this automatically. Closed links and links with
unavailable or coincident three-dimensional endpoints keep their own
lengths. A link with intermediate drawing vertices also keeps its own length
because their elevations are unknown. Model a real bend as separate links
meeting at a junction with a known elevation.

To inspect both lengths before a run, use the same scale as above.

```python
from thapps.temperature import pipe_section_lengths

inside, outside = pipe_section_lengths(
    model.network, model.inputs.pipes,
    demand_nodes=model.inputs.patterns.columns,
    plan_units_per_metre=scale,
)
```

Both dictionaries map ordinary pipe IDs to metres. Initialisation stores
these values as `pipe_length` and `exposed_length` on the links.
`pipe_length` supplies the water-side developing-flow term and, for
inclinations of at least 30° from horizontal, the natural-convection
length for the water film. `exposed_length` also splits a section at a
change in insulation or surrounding solid. It is available for inspection
only. The 1° tolerance controls grouping. The 30° limit selects a heat
transfer correlation using each individual link's inclination.

The link's hydraulic `length`, parcel volume, wetted area and local
conduction distances retain their original meanings. The optional
inclined groups above still control the buoyancy entry zone separately.

## Optional mixer refinement

For networks with ordered-volume mixing valves, use
`CouplingOptions(tmv_demand_substeps=5, tmv_refinement_span_C=2.0)` to
allow five shorter coupled steps during a draw. The default count of one
leaves the interval intact. The controller examines the selected parts of
both inlet profiles only when at least one demand point requests water.
A pump request alone cannot activate refinement. The options require
sequential transport, fixed source heads, no unmanaged speed patterns,
no native controls and no separate stream preview export.

A uniform draw can stay on the base interval. A rejected full-port shortcut
or a flow-weighted inlet temperature range at or above the chosen threshold
triggers refinement for the network. The controller recalculates the split,
hydraulics, transport and heat exchange in each part. Independent heat
integration controls still apply. This numerical rule does not specify
a physical actuator response time.

The output grid remains unchanged. Use `observe_step` to inspect the
hydraulic solutions inside an interval. The optional `observe_arrivals`
callback receives node histories as pairs of elapsed seconds and temperature
in °C within a moving interval, followed by its duration in seconds.
The [School checks](../examples/school/feasibility/run.py) illustrate both.
