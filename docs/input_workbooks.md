<a id="thapps-input-workbooks"></a>

# THAPPS inputs and run settings

**[Set up your project](../README.md#run-your-own-network)** · **[Configure your project](#configure-your-project)** · **[Check and start the run](#check-and-start-the-run)** · [Python API](#python-api)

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
[`load_model`](#python-api) and before `model.run`. WNTR supplies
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

Choose starting temperatures that represent the conditions at the beginning of your run. You can enter measured or assumed values directly in the **Pipes** sheet. A preliminary simulation is optional.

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

**Enter the scheduled flow in L/min.** Use the pump ID in **Patterns**, for
example `P_CIRC`. Choose [one circulation mode](../README.md#choose-the-circulation-mode)
for the run. Both `demand_compensated` and `idle_only` require the pump ID in
the `supplies` list of its mixer in **Valves**. Each scheduled pump belongs
to one mixer and each mixer can have at most one pump in these modes.
For a scheduled standalone pump use `additive`. The same schedule format
applies to all three modes.

- Enter a row at elapsed time zero, then add a row whenever **any** scheduled value changes. All columns share this time axis.
- Fill every cell on each row, including pump values that stay the same. Blank cells are invalid. For constant circulation, fill the pump column down once.
- At each sampling time, THAPPS takes the latest row at or before that time. Values hold until the next change. The last row continues to the end. Enter further days explicitly if the schedule repeats.
- To stop circulation overnight, enter zero at shutdown and on every intervening row. Restore the daytime value on the restart row. Align changes with the simulation step.

**How the default `demand_compensated` mode works.** Let $B(t)$ be the pump value from the current
row and $D(t)$ the total hot-water demand on this circulation loop. THAPPS adds its direct outlet
demands and the **hot-inlet requests** of its immediate child mixers. A
child mixer can take part of a draw from its cold inlet. Its hot share
depends on the current inlet temperatures and target. A separate cold-only
outlet contributes nothing to this sum. A downstream mixer in cold-only
operation also contributes zero. Compute this demand before adding the
pump request. Only then does the central mixer split its total between its
own hot and cold inlets. In the school example $D(t)$ is the sum of the
six local hot-inlet requests, `VH_TMV_LOCAL_1` through `VH_TMV_LOCAL_6`.
The central hot-inlet request, `VH_TMV_CENTRAL`, is a different quantity.

$$
Q_{\mathrm{pump,request}}(t) = \max\left(0,\ B(t)-D(t)\right)
$$

Enter $B(t)$ directly. THAPPS performs the subtraction once. If the draw
equals or exceeds the scheduled value, the pump stops. The draw continues.
The mixer supplies the draw plus the remaining circulation request. THAPPS
treats a residual request at or below its numerical zero-flow tolerance as zero.

**Worked example with demand compensation.** The simulation starts at 06:00. A single tap connected
directly to this mixer accounts for its entire draw. These are the three
columns to enter in **Patterns**.

| Time (s), flows in L/min | Tap | P_CIRC |
| ---: | ---: | ---: |
| 0 | 0 | 4 |
| 600 | 2 | 4 |
| 900 | 2 | 3 |
| 1200 | 3 | 3 |
| 1500 | 0 | 4 |
| 57600 | 0 | 0 |
| 86400 | 0 | 4 |

At 06:10 the 2 L/min draw leaves 2 L/min for circulation. At 06:15 the
draw is unchanged, but the scheduled flow drops to 3 L/min. The pump
now requests 1 L/min. At 06:20 it stops, then restarts at 06:25. The
zero at 57,600 s turns it off from 22:00 until 06:00 the next day.

At 06:10 the `additive` request would still be 4 L/min and `idle_only`
would request zero. If only a cold tap were running, the pump would
request 4 L/min in **all three modes**. Both demand-responsive modes
use the same loop demand $D(t)$. `idle_only` requests the full schedule
when $D(t)$ is zero within the numerical flow tolerance, and zero
otherwise. A scheduled zero closes the pump in every mode.

**Check the delivered flow.** A zero request closes the pump. A positive
request operates it at its INP base speed. For example, with `SPEED 0.75`,
both a 2 and a 4 L/min request use speed 0.75. The pump curve, valves and
system losses determine what EPANET delivers. Compare requested flow,
actual flow and status in the pump plots. If the requested circulation
cannot be delivered, check the pump curve and system losses.

A workbook command takes precedence over an INP speed pattern.
Keep native controls off the commanded pumps and mixer inlet valves.
An independent pump operated only by its INP speed pattern can stay out of
**Patterns**.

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
| Circulation loop | Pump ID from Patterns | Pump request after applying the [circulation rule](#pump-commands-and-inp-patterns) |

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

Start with the [installation](../README.md#get-started) and [project instructions](../README.md#run-your-own-network). Your project has two Python files, `run.py` and `config.py`, and three model files in `inputs/`. The installed THAPPS package performs the calculation. The runner reads the settings and inputs, logs progress and prepares the standard dashboard.

| What you want to change | Where to edit |
| --- | --- |
| Connections, lengths, internal diameters, roughness, elevations and coordinates | EPANET `.inp` file. Use [Darcy–Weisbach](#hydraulic-settings-and-diagnostics). |
| Starting and ambient temperatures, construction, insulation and heater setpoints | [Pipes](#pipes) in the network workbook |
| Fixture demands and scheduled pump flows | [Patterns](#patterns) in the network workbook |
| Mixer targets, modes and which outlets each mixer supplies | [Valves](#valves) in the network workbook |
| Water, air and material property curves | [Physical properties](#physical-properties) workbook |
| Input filenames, run names and location, timing, plan scale, source temperature override, circulation mode, CTMI and optional flow table | [`config.py`](#configure-your-project) |

### Configure your project

Begin with the [short configuration or full template](../README.md#project-configuration).
Replace the contents of your own `config.py`. Only `DURATION_S` is required.
The runner supplies generic defaults for omitted lines. A misspelt
upper-case setting stops validation. Prefix your own helper constants
with an underscore. If you prefer the [Python API](#python-api), supply
the same three model files directly and skip both scripts.

Use quotes for names and filenames, a decimal point for numbers and
`None` without quotes. The [school settings](../examples/school/config.py)
show the extra values for that specific network.

#### Project names and paths

| Setting | How to choose it |
| --- | --- |
| `PROJECT` | The default `None` uses the folder containing `run.py`. Set a short name such as `"WestWing"` to group results under another name. |
| `CASE` | One folder name, by default `"Baseline"`. It also names the dashboard files. Keep path separators out of both names. |
| `LABEL` | Descriptive text for the second part of the dashboard heading. If it matches `CASE` the heading appears once. The default `"network"` uses the INP filename without its extension. |
| `RESULTS_ROOT` | Root for new projects. The default `"results"` is relative to the terminal's working directory. Use an absolute path such as `"D:/Simulations"` for a fixed location. |
| `FREE_SPACE_RESERVE_GIB` | For runs of at least 86,400 s, the runner pauses at or below this much free space (default 10.6 GiB) and resumes above the reserve plus 1 GiB. Zero disables the pause. [Estimate disk space](../README.md#estimate-disk-space-before-a-long-run) before starting. |
| `INP_FILE` | EPANET network filename. Default `"network.inp"`. |
| `NETWORK_PROPERTIES_FILE` | Workbook with `Pipes`, `Patterns` and `Valves`. Default `"network_properties.xlsx"`. |
| `PHYSICAL_PROPERTIES_FILE` | Workbook with fluid and material property tables. Default `"physical_properties.xlsx"`. |

The three input paths are relative to `inputs/` beside `run.py`, regardless of the terminal's working directory. For a file called `inputs/wing_A.inp`, use `INP_FILE = "wing_A.inp"`. This changes the network read by the runner. `PROJECT` and `CASE` still determine where its results go.

The default path is `RESULTS_ROOT/<project>/<UTC timestamp>/<case>/`. With `PROJECT = "WestWing"` and `CASE = "LowerFlow"`, an ordinary run saves `results/WestWing/<timestamp>/LowerFlow/`. The timestamp identifies when you launched the calculation. The clock displayed in the dashboard belongs to the simulated network.

#### Simulation settings

| Setting | How to choose it |
| --- | --- |
| `DURATION_S` | Required. Positive whole seconds. For example, `2 * 60 * 60` runs two hours. End each draw explicitly because the last pattern row stays in force. |
| `TIME_STEP_S` | Positive whole seconds (default 5) between [saved reports](#read-saved-time-series). Use a step short enough to capture changes in demand. It also sets the base sampling interval for the calculation. |
| `CLOCK_START` | Dashboard time at elapsed zero, e.g. `"06:00"` or `"Thursday 06:00"`. The viewer uses the time of day and numbers the days from Day 1. The default `None` uses the INP `START CLOCKTIME` when available. Changing this label leaves the demand schedule unchanged. |
| `SOURCE_TEMPERATURE_C` | A [source temperature](../README.md#where-the-source-temperature-comes-from) is required. The default `None` reads the common `source_T (°C)` of the workbook's boundary rows. With no common value, set the reservoir temperature explicitly, e.g. `7.0` for 7 °C. Keep the required temperatures on individual boundary rows. |
| `PLAN_UNITS_PER_METRE` | Number of horizontal [drawing units per metre](#drawing-scale-and-pipe-inclination). Use `1` for metres (default), `100` for centimetres or `1000` for millimetres. This affects the calculation of pipe inclination and the map scale. |
| `CIRCULATION_MODE` | See [the three operating rules](../README.md#choose-the-circulation-mode). Omit for automatic selection. The default for a pump assigned to a mixer is `"demand_compensated"`. Standalone schedules use `"additive"`. The flow column stays in **Patterns**. |
| `CTMI_CARDINAL_C` | Original CTMI for TWBE and TWPE. Default `(9.7, 38.5, 48.3)` in °C. Supply three finite temperatures in increasing order, with the optimum above the midpoint of the minimum and maximum. The same curve applies to bulk water and the wetted wall. [TLRP](#tlrp-source-and-saved-parameters) uses its own curve. |
| `HEATER_BOUNDARIES` | Link IDs for [flow measurements](#system-flows-and-volumes) for **Hot-water system flows and volumes**. The default `None` defines no measurement points. [Heater details and energy](../README.md#which-pipes-does-the-flow-table-measure) remain independent. |

For example, with `CLOCK_START = "06:00"` a draw at 900 s in **Patterns** starts at 06:15 on Day 1. To move the draw to 06:20 while keeping the same start time, change the pattern time to 1,200 s. Supply the [starting temperatures](#starting-temperatures) in the workbook for the conditions at elapsed zero.

For a mixed network with both assigned and standalone scheduled pumps,
select `"additive"` to keep every scheduled request. The two rules that
respond to demand require a mixer for every scheduled pump. The validation
report lists the selected mode and pump IDs.

#### Standard model settings

The [standard project runner](../examples/school/run.py) uses the same thermal
and hydraulic methods across projects. Supply the network and its operating
schedule in the input files. THAPPS handles the following calculations.

- **Heat exchange.** Implicit integration solves the water and separate wall temperatures together at the end of each thermal step. THAPPS merges similar adjacent parcels. It uses the Richardson criterion and an axial convection coefficient of `0.00025`. [Drawing scale](#drawing-scale-and-pipe-inclination) controls how it recognises inclined pipe sections.
- **Mixing.** THAPPS uses the ordered volumes arriving at the inlets, closes ports with zero request and normally regulates one inlet during a draw. See [inlet status](#reading-mixer-results) and [automatic refinement](#automatic-mixer-refinement).
- **Circulation.** [The scheduled flow](#pump-commands-and-inp-patterns) and selected mode determine the request. EPANET calculates the delivered flow.
- **Hydraulics.** On compatible networks, the solver can retry a failed hydraulic step or [recover an isolated loop](#pressure-reference-for-an-isolated-circulation-loop). With native controls, variable source heads or a retained pump speed pattern, THAPPS keeps the EPANET clock running. Leave standalone valve settings in the INP.

The implementation is in [temperature.py](../thapps/temperature.py) for
heat exchange, [coupled.py](../thapps/coupled.py) for the joint solve and
[tmv.py](../thapps/tmv.py) for mixer and pump requests. A standard project
needs no numerical solver settings in `config.py`.

#### Check the measurement links

For **Hot-water system flows and volumes**, set `fresh` and `outlet`, then
add any relevant rows from the [complete schematic and example](../README.md#a-complete-example).
Use the exact INP link IDs. The check lists their start and end nodes.
Verify that they point upstream to downstream along each intended path,
including the return towards the plant. A valid ID alone cannot establish
the right measurement location or the intended direction.
The setting affects the table only. Check valves and other directional
components also have hydraulic roles. Preserve their intended operation.

### Check and start the run

From your project folder, with the THAPPS environment active, check the files first.

```console
python run.py --validate
```

Review the link count, planned saved reports, drawing scale, pump mode if shown and planned output path. This check does not solve the hydraulic or thermal model. Verify your chosen coordinates, units, temperatures and controls, then try a short run to inspect the behaviour.

| Command | Result |
| --- | --- |
| `python run.py --duration 120` | Run the first two minutes if the configured duration is at least 120 s. The next full run starts again at time zero. |
| `python run.py` | Run `DURATION_S` and prepare the standard dashboard. |
| `python run.py --output-dir "../trials"` | Put the timestamp and case directly under `../trials/` for this invocation. |

Each run creates its own folder. Wait for **Open dashboard**, then [open the results](../README.md#find-and-open-a-saved-run).

### TLRP source and saved parameters

**Thermal log-reduction potential (TLRP)** is a calculated indicator. THAPPS
uses the temperature data from [Cervero-Aragó et al. (2015)](https://doi.org/10.1371/journal.pone.0134726),
[Table 4](https://doi.org/10.1371/journal.pone.0134726.t004) and the accompanying
Results text. At 55 °C the upper time in the text is 50 minutes and the
table gives 51 minutes. THAPPS uses the text value of **50 minutes**.
The interpolation and accumulation rules belong to THAPPS.

| Question | Where to look |
| --- | --- |
| What curve does this version use? | In [`thapps/indicators.py`](../thapps/indicators.py), `default_surface_settings()` returns a fresh dictionary. The `inactivation` entry contains `temperature_C`, `log10_per_s`, `above_range` and `source`. |
| How does it calculate intermediate values? | `inactivation_rate()` interpolates the logarithm of the rate. Below the first point the rate is zero. Above the last point it stays at the final value. |
| What did a saved dashboard use? | In `supporting_data/indicators/indicator_summary.json`, read `parameters.inactivation`. The original CTMI temperatures are stored separately in `parameters.bulk_cardinal_C` and `parameters.wall_cardinal_C`. |
| What does a TLRP filter change? | The two presets and custom limit in **TWPE tools** select which pipes are shown. They leave the saved TLRP and the original CTMI unchanged. |

THAPPS accumulates the rate over time. For the wetted wall it weights local
contributions by contact area. For bulk water the history travels with each
parcel. These quantities describe modelled potential. They do not measure
microbial concentrations or certify the safety of a system.

For a research comparison, keep a separate settings dictionary and document
its source with the run. The [Python API](#python-project-settings) accepts
that dictionary as `indicator_options`. Editing the installed package is
unnecessary.

## Python API

Use this section if you want to call THAPPS from a Python program. The project runner above already performs these steps. Direct API calls use the arguments in your program and do not read `config.py`.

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
results = model.run(duration_s=1800, time_step_s=1, results_dir="results")
print(results.dashboard_opener)
```

### Python project settings

With the three files already loaded, `model.run(results_dir="results")`
is sufficient to save a dashboard using the defaults. Omitting the
directory keeps the results in memory. Review the timing and plan units
before using the defaults. The saved API uses the same numerical methods and
indicator curves as the project runner. Use the settings that describe
your network.

| Project setting | Direct Python equivalent |
| --- | --- |
| `DURATION_S` and `TIME_STEP_S` | `model.run(duration_s=1800, time_step_s=1, results_dir="results")` shows a half-hour run at one-second intervals. The API defaults are 1,800 s and 5 s when omitted. The script requires an explicit duration and also defaults to 5 s. |
| `PLAN_UNITS_PER_METRE` | Pass `plan_units_per_metre=100` to `model.run` for centimetres. The default is metres. |
| `CIRCULATION_MODE` | Omit for [automatic selection](../README.md#choose-the-circulation-mode), or pass for example `circulation_mode="idle_only"` to `model.run`. The saved mode is `coupled.circulation_control_mode` in `supporting_data/run_summary.json`. |
| `CTMI_CARDINAL_C` | Pass the three temperatures as `ctmi_cardinal_C` to `model.run` to change the original CTMI. Omit to keep the standard curve. |
| `HEATER_BOUNDARIES` | Pass the [measurement links](#system-flows-and-volumes) as `heater_boundaries` to `model.run`. Heater geometry and network energy remain independent. |

For a research calculation, a complete `coupling_options` object already
supplies the circulation mode, and a complete `indicator_options` dictionary
supplies the CTMI. Specify each choice in one place. THAPPS rejects a
duplicate before creating an output directory.

### Source and initial temperatures

For a model with no boundary rows or different boundary temperatures, pass the reservoir temperature
to `load_model`, for example `source_temperature_C=7`. A separate
`initial_temperatures` argument is available for a saved thermal snapshot.
By default the starting temperatures come from the workbook.

A snapshot CSV gives `ID` and `initial_T_C` for every ordinary pipe, heater
and boundary. Include `initial_pipe_wall_T_C` to restore the wall separately.
The snapshot initialises temperatures only. Parcel histories, water age
and cumulative indicators start afresh.

A detailed circulation snapshot can include five additional
fields for a pipe divided by a buoyancy entry boundary. They are
`initial_entry_fraction`, `initial_entry_T_C`, `initial_entry_wall_T_C`,
`initial_remainder_T_C` and `initial_remainder_wall_T_C`. The entry
is the upper portion in either INP direction. Leave all five blank
for ordinary pipes. A snapshot with none of these columns starts both
parts from their common pipe temperatures. These fields belong to the
generated snapshot and require no new workbook columns.

For a separate in-memory calculation, omit `results_dir` and `output_dir` when calling `model.run`. This keeps the results in memory and skips the saved viewer.

The saved example creates `results/network/` from `network.inp`. To name the run
yourself, use `output_dir="results/trial_01"` instead of `results_dir`.
A repeated name gets a suffix (`_2`, `_3`, …). Choose `on_exists="error"`
to stop on a collision. Load the model afresh for each independent run.
See [the output guide](../README.md#choose-the-right-file) for the files
inside a run. Scripts that already construct a WNTR network, parsed
inputs and interpolators can call `thapps.coupled.run_coupled` directly.
Both interfaces use the same coupled solver.

### Read saved time series

Each **saved report** records the network state at a single reporting time.
A standard saved run uses `time_step_s` as its reporting interval. It includes
time zero and the final state. If the duration is not a multiple of the step,
the final interval is shorter. Internal solver steps between these times do
not each add a report. Zooming or grouping points for display leaves the
saved report count unchanged. See the [disk space estimate](../README.md#estimate-disk-space-before-a-long-run).

Use `thapps.results.read_result_table` to extract one table from an
existing run without loading the model again. Read `run_summary.json`
from `results.storage_path` and pass it as the run record. This path
is `results/network/supporting_data/` for the example above. For older
flat exports, use the folder that contains `run_summary.json`. Supply one ID or
a list of IDs in `columns`.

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

See [How to read the exposure indicators](../README.md#how-to-read-the-exposure-indicators) for the CTMI model and the definitions of TWPE, TWBE and TLRP.

On Windows, open `Open network dashboard.cmd` in `results/network/`.
The `dashboard/` folder contains the complete viewer. The adjacent
`supporting_data/` folder is needed to rebuild it. A dashboard needs a
complete streamed history with a positive duration and a report step,
both in whole seconds. It can use
a step longer than one second, including a shorter final interval.
Indicator layers depend on what the run recorded. Networks without
plan coordinates can use a schematic view.

To export again from a saved run, keep the original network and result
folder, including the heat files. For example, the following command
uses `results/network/` from the script above and writes a separate viewer
called East. Choose an unused name.

```console
python -m thapps.dashboard --case East results/network inputs/network.inp --output results/East.html
```

Saved projects record the pipe properties. When rebuilding a dashboard, add `--network-properties inputs/network_properties.xlsx`
to the command above if construction details are missing. Use the workbook
from that run. The exporter checks its saved checksum and the pipe IDs.
If the original workbook cannot be verified, omit that argument. The INP
still supplies the internal diameters.

Automatic exports use the saved run name for the files and for the
first part of the title. The example above is a manual export. The first
value after `--case` specifies the display label and `--output` selects
the HTML filename and the stem of its companion files. Changing the
workbook filename does not change the title. THAPPS adds *Schematic layout*
when it generates a schematic in place of supplied coordinates.

1. For a short run open `East.html` directly. For a larger one use
   `Open East.cmd` or [the Python launcher](#connect-results-automatically-on-this-computer).
   The launcher checks its own HTML and indexed results before displaying the network.
   If the files are missing or mismatched, restore the original export together.
2. **Static** shows **Static properties** and **Performance results**.
   The former includes network classification, internal diameter and,
   when saved, pipe material, insulation thickness and insulation thermal conductivity.
   The latter includes peaks, totals and other whole-run indicators.
   For surface TLRP, Static divides the final total by the full run length
   in days. Dynamic divides the total at the map clock by elapsed days.
   Both show the cumulative value in parentheses. **Colour max** on either
   map sets a shared limit. Choose **Peak** for the highest running average
   or **Final** for the highest full-run average when the limits differ.
   **Total TWPE** and **Peak TWBE** show equivalent time in `HH:MM:SS`
   on maps and in rankings. Hours continue past 24. Plot tooltips can
   show hundredths of a second. CSV files retain numeric equivalent hours.
   Type a **Colour max** for a continuous scale or choose **Full scale**
   to reset it. For **Radial heat rate**, enter the positive magnitude.
   Both limits change together so that zero remains at the centre.
   Extra comparisons from **TWPE tools** appear under **Added TWPE layers**.
   **Dynamic** follows the map clock. Both maps share a single set of pan,
   zoom and **Fit** controls. Switching the network filter keeps the view
   and the inspected link. Use **Labels** for equipment, source and demand
   names. **Distance grid** gives coordinates in metres in plan and
   elevation. In 3D the scale bar is always visible.
   If several pipes are close to the pointer, **Links near last click**
   lists the candidates in the current view. Choose the intended ID or
   zoom in and click again. The list describes proximity on the screen.
   Pipes on different floors can appear together.
3. Click the map clock to enter a time, or choose Full, Day, 2 hours
   or 10 min. Changing scale keeps the selected report. You can also use
   the slider. Shift with an arrow steps one report. Select elements
   and variables for the plots. Most optimised selections load
   automatically. When **Load plots** appears, use it in the plot
   toolbar or the affected panel to read all pending series together.
   Changing the range also loads the selection.
   Drag across the overview or any chart
   to zoom all plots together. **Set plot range** accepts an exact start
   and duration. With one-second reports, a 300 s plot starting at 08:00:00 ends at 08:04:59.
   Back and Forward revisit plot ranges. **Show start** moves the map
   to the first plotted report once.
4. Open **TWPE tools** to compare hot distribution pipes. The original
   layer starts at **Off · all pipes**. Try **Below 4 log₁₀/day** or
   **Below 12 log₁₀/day**, or choose **Custom limit**. The filter keeps
   hot distribution pipes with a full-run mean daily inner-surface TLRP
   strictly below the chosen value. Other domains stay unchanged.
   **Add to Static** creates a comparison layer for this session.
   **Show layer** returns to a comparison you already added.
   A comparison leaves the simulation inputs and recorded results intact.
   If a surface temperature distribution was recorded, changing the CTMI
   temperatures reweights that distribution. The alternative TWPE is an
   estimate based on the occupied bins. The original layer remains
   available. An alternative CTMI curve leaves the stored TLRP unchanged.
   The distribution does not contain the time order of temperatures.

#### Connect results automatically on this computer

The generated Windows shortcut `Open East.cmd` and the portable Python
launcher `East.viewer.pyz` look beside themselves for `East.html` and
`East.thplots`. The launcher checks the HTML and file index. Keep all
four filenames intact when moving the directory. Use the following
command from the project root for the East example.

```console
python results/East.viewer.pyz
```

Add `--check` to verify this pairing without opening the browser.
The launcher serves the page and requested bytes over local loopback.
Keep the terminal open and press Enter there when finished.
Opening an indexed HTML file by itself gives the launcher name.
Moving the whole folder preserves the link. If you encounter an error,
restore the named file from the same export. The browser checks the
identity of the results index and verifies data slices as it reads them.

With THAPPS installed, you can also append `--open` to the exporter
command or run `python -m thapps.dashboard open results/East.html` for a single
local companion. For numbered downloads, use the included launcher.

The chart resolution follows the range and available width. Long plots
use stored extrema over 60 or 360 reports. Each bin retains the lowest
and highest values and when they first occurred. Thin vertical lines join
separated ranges at adjacent bin boundaries. These visual connections
leave the recorded extrema, timestamps and CSV unchanged. Empty bins
break the line. Device status plots preserve every observed state.
At either end of a selection, the reader uses exact
samples for incomplete bins. Zoom in to see individual saved reports. The
viewer caches recent selections within a memory budget. A new series or
a more detailed view can require another read. **Cancel** restores the
previous view.

By default the exporter uses up to 360 saved reports per history
block and reduces this bound for wide networks. `--block-reports` changes
that limit. The indexed file groups exact traces by element and variable.
For maps it groups values by layer, with up to 30 reports per page. Each
radial page carries the running totals at its start and the within-report
reversals. Heater boundaries and mixer details load separately when
selected. Allow several GiB for large models. The exporter builds the
index directly while reading the reports. It writes one companion for
long runs and leaves earlier exports untouched.

#### Share a dashboard without rerunning the simulation

For a short run, share the self-contained HTML. For long runs share the
entire `dashboard/` folder, including the two opening files. Keep the original
simulation files for analyses outside the dashboard.

For a download service with a per-file size limit, prepare a new folder
outside the checkout. First check the pair, then create the files.

```console
python -m thapps.dashboard share results/East.html results/East.thplots
python -m thapps.dashboard share results/East.html results/East.thplots --parts ../East-download
```

The second command needs room for a copy. It checks each saved slice,
splits large files into balanced parts of at most 2,000 MiB each and
verifies the copies. Distribute the contents with your licence and
attribution. Keep the HTML, launchers and all numbered parts together with
their original names. The Windows command or Python launcher reads these parts
as one dataset, without creating a second assembled file. The reader needs
Python 3.11 or later. To verify every downloaded part in full, add `--check`
to the Python launcher. The included `HOW_TO_OPEN.txt` lists the commands.

For online viewing, put a single complete indexed file on a public
HTTPS host that supports byte ranges. Use the final URL and a new HTML
filename. Replace the example address below with the public file URL.

```console
python -m thapps.dashboard share results/East.html results/East.thplots --web-url https://data.example.org/East.thplots --output results/East-online.html
```

This creates a local HTML file. Neither command uploads data. Serve the
new HTML over HTTPS. The file host must honour range requests with HTTP
206, an exact `Content-Range` and `Content-Length`, and unchanged bytes.
Disable transparent compression for these files. Permit the dashboard's
origin with `Access-Control-Allow-Origin` and expose `Content-Range`
with `Access-Control-Expose-Headers`. Use a direct public link without
redirects, tokens or cookies. The browser checks the index against the
local original and checks individual slices on access. If the host is
unavailable at startup, the dashboard shows an error. Restore the hosted data or open the matching offline package separately.

#### Query selected results in Python

Use `read_plot_series` to retrieve individual series without opening
the original history or starting a browser. Replace the element IDs
with IDs in your model. Both bounds are inclusive. Leave them out to
retrieve the whole run for just those series.

```python
from thapps.results import read_plot_series

keys = [("temp", "Pipe_1"), ("demand", "Tap_1")]
data = read_plot_series("results/East.html", "results/East.thplots", keys,
                        start_s=120, end_s=179)
temperature, demand = (data[key] for key in keys)
active = demand > 0
if active.any():
    print(temperature[active].min(), temperature[active].max())
```

Each value is a saved report in the viewer's base units. Use the
original tables for signed flows, numerical diagnostics and quantities
outside the viewer. The rate variables `rw`, `net` and `hPower` have
no preceding interval for second zero and return NaN there.

| Element | Variable keys |
| --- | --- |
| Pipe | `temp` °C, `flow` L/min, `velocity` m/s, `rw` and `net` W/m |
| Demand node | `nt` °C, `demand` L/min, `pressure` kPa, `head` m |
| Heater | `hPower` kW, `hEnergy` kWh, `hInlet` L/min, `hWater` °C |
| Valve | `vFlow` L/min, `vRequest` L/min for controlled inlets, `vState` |
| Pump | `pActual` and `pRequest` L/min, `pState`, `pDelta` m, `pReturn` °C, `pPower` W, `pEnergy` Wh |

#### System flows and volumes

For a network with heaters, expand **Heater details** below the maps to
check heights, volumes, connections and component names. The values are
fixed. The [school example](../examples/school/README.md) shows a split
heater body with a return connection.

The [complete example with a diagram](../README.md#a-complete-example)
shows all ten keys for `HEATER_BOUNDARIES`. A table requires `fresh` and
`outlet`. The other eight keys are optional. Omit the whole setting or use
`None` if the table does not apply. Collapsing a configured table leaves
its measurements available.

Use one link ID per row or an array of IDs for parallel paths. Every link
must point from the intended upstream node to the intended downstream node
in the INP. THAPPS checks the IDs and reports their endpoints when you run
`python run.py --validate`. You decide whether the locations and directions
are correct. A measured flow against the INP direction remains negative.

For example, the following system has a common fresh supply, a common
outlet and three parallel returns. It has no central mixing valve.

```json
{
  "fresh": "ColdFeed",
  "outlet": "HotSupply",
  "return_to_heaters": ["ReturnA", "ReturnB", "ReturnC"]
}
```

The three return link flows are added once each. Use the same object as
the value of `HEATER_BOUNDARIES` in `config.py`, as the `heater_boundaries`
argument to `model.run`, or in a JSON file supplied to the dashboard
exporter with `--heater-boundaries boundaries.json`. When migrating an older
configuration, check all the INP directions before replacing the old
link-to-sign mappings with IDs.

The table groups measurements when the corresponding links are supplied.

* **Combined fresh water** adds `fresh` and `bypass` before either receives
  any returning water.
* **Circulation return** uses `circulation_return` before the split. The
  rows `return_to_heaters` and `return_to_tmv` explain where it goes.
* **Central TMV outlet** uses `central_tmv_outlet` as a separate check on
  the sum of the two inlet flows. The hot inlet defaults to `outlet` and
  the cold inlet to `bypass` plus `return_to_tmv` when both are present.
  Supply `central_tmv_hot` or `central_tmv_cold` to measure the corresponding
  inlet directly. The table groups the outlet with its inlets only when
  it can account for both inlet paths.
* **Distribution boundary** uses `distribution` for an independent
  measurement, such as a single wing downstream of the central mixer.

The same water may pass through several rows. Leave out intermediate
heaters in series. For the actual three-heater layout, see
[the seven S0 links](../examples/school/README.md#heater-measurements).

The flow is signed at the map clock. **Since run start** integrates each
saved rate over the following interval, up to the map time. Multiply L/min
by the interval in seconds and divide by 60 to obtain litres. The final
sample adds no volume. **Whole run** always covers the full duration.
Totals use unrounded readings. The dashboard displays flows below 0.1 L/min
and volumes below 0.01 L in magnitude as zero. The outlet pipe reading and its
difference from the two inlet contributions are available on hover.
**Map report CSV** includes the unrounded outlet pipe measurement as
`central_tmv_outlet` and the grouped result as `central_tmv_inlet_sum`.

#### Energy input and heat transfer

Open this table below the maps for the **whole network**. It also works
without hot-water boundaries. Set the map clock to read **Since run start**.
The **Whole run** column is fixed. Changing map filters, selected devices
or the plot range leaves both columns unchanged. To compare two times,
subtract the earlier cumulative reading from the later one.

* **Total energy supplied to the network** (`E_ext`) adds net hydraulic
  energy input from all pumps, heat supplied by all heaters and
  radial heat gained by pipes from their surroundings (`Q_in`).
* **Gross heat exchange with the surroundings** (`Q_gross`) adds
  the magnitudes of heat entering and leaving the pipes through their
  walls (`Q_in` and `Q_out`). Heat gain contributes to the energy entering
  the network and to the total exchange with the surroundings.

Both heat quantities use each ordinary pipe's full length and distinguish
gain and loss even when heat reverses within a report. Heat transferred
between network elements stays internal. Heater components are counted
in the heater total. The calculation excludes equipment efficiency.

Each cumulative pump or heater trace describes one device. The table
sums the energy delivered to the water by all devices of that type,
including devices outside the plot selection. To check the total, add
the readings at the same report time using the same units. An idle
device can have accumulated energy earlier in the run.

The table omits equipment absent from the network. When pumps exist but
their work history is missing, the pump contribution and total supplied
energy are unavailable. For an export with estimated pump work, the
viewer identifies the estimate. Standard exports integrate pump work over
the simulation steps, independently of the reporting interval.

Switch between kWh and Wh for display. Hover over a number to see more
digits. **Map report CSV** exports the cumulative values in kWh before
display rounding, with one row per quantity including a single `Q_in` row.
The CSV keeps a consistent set of rows across runs. Absent equipment
contributes zero. Unavailable work is left blank.

#### Valve histories

Under **Valves**, select a mixer by its input ID. Entering either inlet ID
also selects the pair. For example, entering `VH_MixEast` adds both
`VH_MixEast` and `VC_MixEast`. A click on either legend entry removes both.
Choose **Requested flow** and **Valve status** for mixer inlets. An active
flow-control valve enforces its flow setting. An open port can pass the
balance of the request. In a mixed selection **Actual flow** covers
standalone valves and pipe check valves only.

Hover over a requested flow trace to read both inlets at one plot time.
The tooltip and the details table flag actual signed flow if it differs
from the request by at least 0.1 L/min at that report. The comparison uses
unrounded values at one instant. The report CSV still includes both
measurements, including small residuals.
Controller temperatures appear where the controller sampled water.
The combined request uses the two unrounded inlet requests and includes
any recirculation requested through that mixer. For a wide time range the
nearest extreme on the selected inlet determines the report. Both readings
come from that report, even when the other inlet peaked at another time.
Click for **TMV details**, including the upstream endpoints, predicted mix
and a report CSV. Drag to zoom. Moving the map clock leaves this selection
alone.

A valve report describes the first decision in that reporting interval.
Additional decisions during numerical refinement require the original
interval records if saved. Keep the source results for other analyses.
The compact viewer covers pipe temperatures, hydraulic and heat variables,
demand nodes and equipment. Indicator histories depend on what the run
recorded. The exporter uses the whole-run indicator table for age, TWPE,
TWBE and fixed-location TLRP. The TWBE tooltips retain the paired TLRP
at the respective peaks.

### Inspect a network window

In **Plots**, choose the elements and variables to inspect. Drag across
a plot or the overview to zoom into an interval. **Full run** restores
the complete time axis. For a short interval from a long simulation, use
[the indexed reader](#query-selected-results-in-python) in Python.
Use `read_window` on the original results for heat accounts and control
diagnostics. For custom plots of an in-memory run, `results.for_plotting()`
returns the hydraulic and temperature data.

### Heat exchange results

Use the heat recorded during the simulation. A history of bulk water
temperatures and flows alone cannot recover the heat stored in the pipe
wall or the energy supplied by the heaters.

For an in-memory run, export the recorded heat to Excel with the following calls.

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

On an eligible network, THAPPS can retry a non-finite solve at the same
physical time with the same requests in a fresh EPANET project. A second
non-finite result stops that attempt. The restart limit per physical time
still applies. A restart requires constant source heads and no free-surface
tanks, native controls or rules, retained pump speed patterns or standalone
FCVs. Where THAPPS cannot reproduce the state, a non-finite solve stops
the calculation.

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

Standard saved runs include indicators and classification. If the indicator options omit `domains`, the coupled runner infers
them and supplies the detected heater outlets unless `reset_outlets` is
already present. For a customised classification, pass `domains=zones.domains`
and the desired `reset_outlets` in the indicator options. An in-memory calculation without indicators can skip classification. Pressure and velocity limits are optional project choices.
Supply `minimum_fixture_pressure_m` by outlet and `velocity_limits_m_s`
by pipe to `model.run` when a project calls for these checks.
Omitting the limits leaves the pressure and velocity histories available.

## Drawing scale and pipe inclination

Use a drawing with a uniform horizontal scale. In `config.py` set
`PLAN_UNITS_PER_METRE` to `1` for plan coordinates in metres, `100`
for centimetres or `1000` for millimetres. The [school configuration](../examples/school/config.py)
uses centimetres. The thermal calculation and dashboard share this scale.
When using Python directly, pass `plan_units_per_metre` to `model.run`.

THAPPS divides the horizontal distance between each pair of endpoints
by this scale before comparing it with the elevation difference in
metres. The scale applies to both plan axes. Elevation and hydraulic
pipe length retain their values in metres. Inclined-run groups are
optional for calculating angles. They describe continuous sections
for the buoyancy model. For a schematic drawing, supply physically
scaled coordinates before interpreting the calculated inclinations.

The solver computes each pipe angle separately. For a continuous straight
incline split across multiple links, THAPPS automatically groups the links
for buoyancy and applies the `volume` entry rule. It follows aligned
sections of constant internal diameter downhill. Tees, equipment, draws,
changes in internal diameter and bends separate runs. Single inclined links
retain their own length. For a separate research calculation, the low-level API can apply the entrance rule to a single link. Supply
its length and a one-link group starting at the upper node.

In `volume` mode, the entrance ends where the pipe centreline has fallen by
one internal diameter from the upper end. If the boundary lies inside a
pipe, THAPPS keeps separate water and wall states on each side. Only a
portion within the transport tolerance of an endpoint (1e-15 m³ plus 1e-10
times the pipe volume) is rounded to that endpoint. This mode uses separate
stationary walls and implicit heat exchange. With `equilibrium_scaled`,
timestep control groups both parts by their original pipe, separately for
water and wall. The low-level `exact` mode requires a mesh boundary at the
cutoff when a run crosses it. The `whole_cell` mode includes the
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

## Automatic mixer refinement

During a fixture draw the standard controller examines the selected parts
of the two inlet profiles. A pump request alone cannot activate refinement.
THAPPS can divide an interval into five coupled steps when the source heads
are fixed and there are no native controls or retained speed patterns.
Otherwise it retains the base interval. Saved report times do not change.

A uniform draw can stay on the base interval. A rejected full-port shortcut
or a flow-weighted inlet temperature range at or above 2 °C
triggers refinement for the network. The controller recalculates the split,
hydraulics, transport and heat exchange in each part. Independent heat
integration controls still apply. This numerical rule does not specify
a physical actuator response time.

The output grid remains unchanged. Use `observe_step` to inspect the
hydraulic solutions inside an interval. The optional `observe_arrivals`
callback receives node histories as pairs of elapsed seconds and temperature
in °C within a moving interval, followed by its duration in seconds.
