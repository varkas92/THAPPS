# School

Compare plumbing designs and operating schedules for a school, then
adapt the networks and input workbooks to try your own changes.

## Explore the results

Open any of these interactive examples in your browser. No installation
or simulation is needed.

| Example | What to try first |
| --- | --- |
| [Network design maps](https://varkas92.github.io/THAPPS/school/design.html) | Choose **S0 → S1** and **Insulation thickness** to see where the return insulation changed. |
| [Network performance maps](https://varkas92.github.io/THAPPS/school/performance.html) | Open **Scenario comparison** for the five-day results across all eight configurations. Try **S1 / S2 · Heat traps** to compare the technical rooms. |
| [S0 dashboard](https://varkas92.github.io/THAPPS/school/S0.html) | In **Max**, select **Cold distribution** and **TWPE · inner surface**. Inspect `FM_L014` to see where cold-water exposure peaked over five days. |

The dashboard opens in **Max**, which shows the five-day baseline results.
Select **All** and press **Play** to follow circulation before the first
water draws. The HTML includes 360 one-second reports, from Thursday
06:00:00 to 06:05:59.

For playback across all five days, [run the assessment](assessment/README.md)
and [build the dashboards](maps/README.md#individual-scenario-dashboards)
from the completed batch. Open the resulting `S0.html` and choose
**Open history** to select `S0.thapps` from the same export. The public
download contains the HTML only.

[Open the gallery](https://varkas92.github.io/THAPPS/) to download the examples for offline use.

## Try the example

1. Open the [interactive mixer and heater guide](https://varkas92.github.io/THAPPS/school/mixers_and_heaters.html).
   Change a tap demand, follow the hot and cold flows through the mixers
   and check a heater volume. You can also open the
   [local HTML file](../../docs/interactive/mixers_and_heaters.html) offline.
2. [Install THAPPS](../../README.md#get-started). From the repository root,
   check the baseline inputs and run the first five seconds of S0.

   ```console
   python examples/school/assessment/run.py --cases S0 --validate
   python examples/school/assessment/run.py --cases S0 --duration 5
   ```

3. [Copy the baseline inputs](#copy-the-baseline-inputs) to try your own
   changes, or [run the study](#4-run-the-study) to compare configurations.

## Study configurations

The main study compares seven configurations in sequence. S0 is the baseline.
S1 combines relocation, pipe revisions, a lower circulation request and
thicker return insulation. S2 introduces heat traps and S3 changes
the cold-water routing. S4X, S5X and S6X explore temperature and pump
scheduling changes outside the adopted thermal design criteria.
The optional [S7X comparison](assessment/README.md#optional-s7x-comparison)
retains the S6X pump schedule and restores the S3 temperature settings.

Use one revision of THAPPS for the feasibility checks, assessment and
contribution analysis you intend to compare. Results may change as the
model evolves. To reproduce a published study, use the calculation source,
inputs and environment archived with that study.

## Where to start

| Task | Guide or files |
| --- | --- |
| Check the installation without running a simulation | [Validate the school inputs](#3-validate-and-test-the-installation) |
| Inspect the networks, workbooks and demand patterns | [Model files](#1-identify-the-model-files) and [case inputs](inputs) |
| Review the design criteria and pipe classifications | [Example settings](#2-understand-the-example-settings), [configuration](config.py) and [functional classification](../../docs/input_workbooks.md#functional-classification) |
| Follow how the example passes a case to THAPPS | [Shared school functions](school_example_utilities/cases.py) |
| Check circulation and design loads | [Feasibility checks](feasibility/README.md) |
| Simulate operating schedules | [Five-day assessment](assessment/README.md) |
| Compare designs and performance across cases | [Network maps](maps/README.md) |
| Inspect one run or plot selected nodes and pipes | [Individual dashboards](maps/README.md#individual-scenario-dashboards), [saved time series](maps/README.md#add-time-series-to-a-single-case-map) and [live viewer](../../docs/input_workbooks.md#inspect-a-network-window) |
| Estimate the contributions to S0–S1 energy savings | [Supplementary analysis](analysis/README.md) |

## 1. Identify the model files

Each school case uses three THAPPS input files. The school scripts also
read the example settings described in Section 2 below.

| File | Purpose |
| --- | --- |
| `inputs/<case>/network.inp` | Network connections, geometry, internal diameters and hydraulic properties |
| `inputs/<case>/network_properties_assessment.xlsx` **or** `network_properties_feasibility.xlsx` | Select the workbook for the intended protocol. Both use the same THAPPS format. |
| `inputs/physical_properties.xlsx` | Shared fluid and material properties |

Use lower-case folder names such as `s1` and upper-case case labels such as
`S1` on the command line. For the S0–S6X assessments and the circulation-only
check, the water and wall of each ordinary pipe start at its `initial_T`
from the Pipes sheet. The surrounding temperature is `room_T`. THAPPS
calculates both surface temperatures.

S7X uses the S3 network. The assessment script automatically reads the
[supplied Friday 06:00 snapshot](inputs/s7x/S7X_friday_0600_bulk.csv)
to initialise water and wall temperatures at Thursday 06:00.

The feasibility script saves the water and wall temperatures at the end
of circulation in `circulation_bulk.csv`. Both maximum draws start
independently from this same snapshot, which the script reads automatically.

### Copy the baseline inputs

Create a new folder named `my_network` in the repository root. Copy the
three files below into it so you can edit your model independently of
the supplied example.

| Source | Name in `my_network` |
| --- | --- |
| [S0 network](inputs/s0/network.inp) | `network.inp` |
| [S0 assessment workbook](inputs/s0/network_properties_assessment.xlsx) | `network_properties.xlsx` |
| [Physical properties](inputs/physical_properties.xlsx) | `physical_properties.xlsx` |

Save the following script in the repository root and run it there.
It uses the school controller settings for S0 and saves one minute of
reports in `my_network/results/trial_01`.

```python
from pathlib import Path
from examples.school.config import coupling_options
from thapps.coupled import load_model

folder = Path("my_network")
model = load_model(
    folder / "network.inp",
    folder / "network_properties.xlsx",
    folder / "physical_properties.xlsx",
)
results = model.run(
    duration_s=60,
    time_step_s=1,
    output_dir=folder / "results" / "trial_01",
    coupling_options=coupling_options("S0", assessment=True, patterns=model.inputs.patterns),
)
print(results.summary["report_frames"])
```

A complete run prints `61`, counting the initial state. To see a change
within the first minute, adjust `initial_T` for one ordinary pipe in
`Pipes`, save the workbook and rerun the script with a new output folder
such as `trial_02`. [Compare the saved temperatures](../../docs/input_workbooks.md#read-saved-time-series)
for that pipe. To study a change in `Patterns`, extend the run to include
the draw you edited.

For another building, use the [general Python interface](../../docs/input_workbooks.md#run-your-own-network)
and choose the controller settings for that network. Match identifiers
between the INP and workbook, use [Darcy–Weisbach and absolute roughness](../../docs/input_workbooks.md#hydraulic-settings-and-diagnostics)
and review the [mixer and heater conventions](../../docs/input_workbooks.md#identifiers-and-equipment).
The [school criteria](config.py) and [map layouts](maps/layouts) describe
this example. See the [reuse terms](#reusing-the-school-example) when
adapting its data.

### Read the school identifiers

In the Valves sheet, `TMV_LOCAL_1` is the actual mixing node ID. Its inlet
valves are `VH_TMV_LOCAL_1` (Hot) and `VC_TMV_LOCAL_1` (Cold). “Group 1” is
the study label. The prefixes `B`, `S` and `T` identify washbasin taps,
showers and toilets in the school scripts. Other networks can use their
own outlet IDs.

### Trace a school mixer

In the [interactive guide](../../docs/interactive/mixers_and_heaters.html#school),
select **School mixers**. Switch between **Assessment** and **Feasibility**
to compare the workbook rows. Open the downloaded HTML file in a browser.

Open the Valves sheet of the [S3 assessment workbook](inputs/s3/network_properties_assessment.xlsx).
The arrows lead from a mixer to the entries in its `supplies` cell.
The diagram follows the second local mixer. It groups the other five
local mixers in one box and the six showers in another. Enter each ID
separately in the workbook, with a semicolon between consecutive IDs.

```mermaid
flowchart TD
    c["TMV_CENTRAL"] --> g["TMV_LOCAL_2"]
    c --> other["TMV_LOCAL_1 and TMV_LOCAL_3 to TMV_LOCAL_6"]
    c --> pump["P_CIRC"]
    g --> b3["TMV_B3"]
    g --> b4["TMV_B4"]
    g --> shower["S1 to S6"]
    b3 --> outlet3["B3"]
    b4 --> outlet4["B4"]
```

These four rows reproduce the corresponding cells. The other five local
mixers and their children have their own rows in the workbook.

| TMV | target_T (°C) | supplies | mode |
| --- | ---: | --- | --- |
| `TMV_CENTRAL` | 66 | `TMV_LOCAL_1;TMV_LOCAL_2;TMV_LOCAL_3;TMV_LOCAL_4;TMV_LOCAL_5;TMV_LOCAL_6;P_CIRC` | `automatic` |
| `TMV_LOCAL_2` | 38 | `TMV_B3;TMV_B4;S1;S2;S3;S4;S5;S6` | `automatic` |
| `TMV_B3` | 25 | `B3` | `automatic` |
| `TMV_B4` | 38 | `B4` | `full_cold` |

For example, the hot inlet of `TMV_B3` is `VH_TMV_B3`. Only the flow it
requests through that inlet contributes to the request at `TMV_LOCAL_2`.
In the assessment, `TMV_B4` draws entirely through `VC_TMV_B4`. Its
stored 38 °C target has no effect in `full_cold` mode. Keep `TMV_B4`
in the hierarchy because the connection still exists. In the [feasibility
workbook](inputs/s3/network_properties_feasibility.xlsx) both tap mixers
use `automatic` at 38 °C before the phase controls are applied.

The [two-mixer example](../../docs/input_workbooks.md#one-parent-mixer-and-one-child)
shows how to check a parent flow by hand.

### Check the school heaters

The [heater diagram](../../docs/interactive/mixers_and_heaters.html#heat)
shows the split body and return connection of `HWH_3`.

The three links `HWH_1__inlet`, `HWH_1__body` and `HWH_1__outlet` form one
heater. Its height runs from `HWH_1_bottom` to `HWH_1_top`. The prefix
`HWH_` is a school naming choice. THAPPS takes the group ID before the
first double underscore. Each member has `element_type` set to `heater`.

The supplied networks represent the same three usable water volumes.
S7X reuses the S3 geometry. The volumes below come from the INP dimensions.

| Heater ID | Member links | Height (m) | Modelled water volume (L) |
| --- | ---: | ---: | ---: |
| `HWH_1` | 3 | 2.10 | 1,975 |
| `HWH_2` | 3 | 1.90 | 2,500 |
| `HWH_3` | 5 | 1.90 | 2,500 |
| **Total** | **11** | | **6,975** |

Follow the five member links of the third heater in the [S3 INP](inputs/s3/network.inp).
The return enters between the body sections. The diagram follows the
link directions in the INP.

```mermaid
flowchart TD
    inlet["HP_S3_N009"] -->|HWH_3__inlet| lower["HWH_3_bottom"]
    lower -->|HWH_3__body_lower| connection["HP_S3_N010"]
    ret["HP_S3_N011"] -->|HWH_3__return| connection
    connection -->|HWH_3__body_upper| upper["HWH_3_top"]
    upper -->|HWH_3__outlet| outlet["HP_S3_N012"]
```

For example, `HWH_3__body_lower` and `HWH_3__body_upper` together hold
2,496.612 L. The inlet and outlet hold 1.573 L each. The return connection
`HWH_3__return` holds 0.242 L. All five members together give 2,500 L.
A 2,500 L body would bring the total to 2,503.388 L. The ordinary pipes
between heaters remain separate.

When adapting the model, check each heater against the usable capacity
of the selected equipment. Follow the [heater naming rules](../../docs/input_workbooks.md#heater-groups-and-geometry)
and [volume calculation](../../docs/input_workbooks.md#check-the-usable-water-volume).

## 2. Understand the example settings

Edit design flows in the feasibility workbook and operational draws in
the assessment workbook. Each workbook has its own valve settings, heater
temperatures and pump schedule. For a physical change, edit the INP and
both workbooks. The product sizes and insulation minima in
[config.py](config.py) are reference values for checking those inputs.
The file also sets pressure and velocity limits, controls and indicators.

Start with [feasibility/run.py](feasibility/run.py) or
[assessment/run.py](assessment/run.py). Both launchers use
[school_example_utilities/cases.py](school_example_utilities/cases.py) to select files
and supply school-specific settings. Each calls the same THAPPS model
interface in [coupled.py](../../thapps/coupled.py). The feasibility
launcher defines its three design loads. The assessment launcher uses
the operational patterns directly.

The following dimensions describe the supplied designs. You can change
them without changing the developer tests. When comparing the two
workflows for the same design, keep the physical data consistent in both
workbooks and the shared INP.

The pump has a relative speed of 1.0 in every supplied design. A positive
circulation request runs it at that speed. During a hot draw the controller
reduces the requested circulation flow, down to zero. EPANET determines
the delivered flow. See [pump commands and INP patterns](../../docs/input_workbooks.md#pump-commands-and-inp-patterns)
for guidance on adapting the example.

Each of the 19 mixing valves has a hot and a cold inlet. In each INP
a loss coefficient of 10 on each of the 38 flow-control valves represents
a simplified local resistance based on the port velocity. The preceding
pipe does not repeat this loss. EPANET handles the active control state.
This assumption is specific to this example.

The incoming service has a 60 mm internal diameter in S0. In S1 and S2
the first 28.8 m use 72.1 mm. In S3 through S6X the first 89.2 m use
72.1 mm. The larger sections use 76.1 mm outside diameter copper with
a 2 mm wall and 9 mm of foam. At the contraction to 60 mm, the last
larger element includes a coefficient of 0.2 based on the smaller pipe
velocity, converted to the larger pipe basis by multiplying by (72.1/60)⁴.
The other fitting losses on the element are retained.

In S1 and S2 the shared cold feed from C0012 to C0011 is 58.5 m long.
It uses a 16 mm internal diameter throughout, with a 1 mm copper wall and
6 mm of foam. The uniform section has no intermediate reducer. This limits
the volume to displace before cold water reaches B1 and B2. From S3 the
direction of supply changes and that route becomes part of the incoming
main. The cold approach to the group 1 mixer remains a separate branch.

S0 has 20 mm of insulation along the circulation return. From S1 the return
uses 40 mm of ROCKWOOL 800 on 22 mm outside diameter copper, including
the two paths downstream of the pump. The [contribution comparison](analysis/README.md)
holds the relocated design at 20 mm for the intermediate run to isolate
the effect of increasing return insulation.

The model assigns a single tee allowance of K = 2 on the incoming
pipe for the expected supply direction. On the technical-room inlet
in S0 to S2, the K = 1 bend at C0004 is distinct from the tee farther
along the header. In S3 to S6X the supply direction changes on part of
the main. At C0011 a tee takes the place of the former elbow and
16 to 13 mm reducer. The allowance follows the physical flow path even
when the INP lists a link in the opposite direction. The coefficients
are fixed during each run.

The cold feed to the central mixing valve uses a 32 mm internal diameter
in S0 through S2 and 51 mm in S3 through S6X. The corresponding outside
diameters are 35 and 54 mm. The fresh section has 6 and 9 mm of foam,
respectively. After the circulation return joins, the route retains 20 mm
of rock wool. The separate return inlet remains 20 mm in internal diameter.
S3 and the three exploratory cases share the same physical network.

Both workflows use the same demand-dependent valve control. The one-second
step can divide into five parts during a draw. See the
[controller description](feasibility/README.md#controller-and-timing).

### Pipe dimensions and insulation requirements

The [school design basis](design_basis.md) gives the product references,
conductivities, pressure and velocity criteria and the sizes used for each
insulation thickness. The [study checks](feasibility/README.md#reproduce-the-school-study-checks)
identify the monitoring points and acceptance criteria.

The tables give the school example's design options. The last column
marks sizes used in at least one of S0–S6X. S7X uses the S3 pipes.
For a circular pipe the internal diameter is the outside diameter minus
twice the wall thickness. The INP specifies the internal diameter. The
workbooks give wall and insulation thicknesses in millimetres. THAPPS
converts these values to metres when it loads the workbooks. Use the same
dimensions in both workbooks when editing a design.

#### Copper

| Outside diameter (mm) | Wall thickness (mm) | Internal diameter (mm) | Used in school |
| ---: | ---: | ---: | :--- |
| 10 | 0.8 | 8.4 | Yes |
| 12 | 1 | 10 | No |
| 15 | 1 | 13 | Yes |
| 18 | 1 | 16 | Yes |
| 22 | 1 | 20 | Yes |
| 28 | 1.2 | 25.6 | Yes |
| 35 | 1.5 | 32 | Yes |
| 42 | 1.5 | 39 | Yes |
| 54 | 1.5 | 51 | Yes |
| 64 | 2 | 60 | Yes |
| 76.1 | 2 | 72.1 | Yes |
| 88.9 | 2 | 84.9 | No |
| 108 | 2.5 | 103 | No |

#### PEX

| Outside diameter (mm) | Wall thickness (mm) | Internal diameter (mm) | Used in school |
| ---: | ---: | ---: | :--- |
| 15 | 2.5 | 10 | Yes |
| 16 | 2.2 | 11.6 | Yes |
| 18 | 2.5 | 13 | Yes |
| 20 | 2.8 | 14.4 | Yes |
| 22 | 3 | 16 | Yes |
| 25 | 3.5 | 18 | No |
| 28 | 4 | 20 | No |
| 32 | 4.4 | 23.2 | No |
| 40 | 5.5 | 29 | No |
| 50 | 6.9 | 36.2 | No |
| 63 | 8.6 | 45.8 | No |

#### Insulation

These minima apply to the specified insulated copper pipes. The example
also includes bare copper sections and uninsulated PEX branches.

| Material | Copper outside diameters (mm) | Minimum (mm) | Thicknesses used (mm) |
| --- | --- | ---: | --- |
| ArmaFlex XG | 10, 12, 15, 18, 22, 28, 35 | 6 | 6 or 9 |
| ArmaFlex XG | 42, 54, 64, 76.1 | 9 | 9 |
| ROCKWOOL 800 | 18, 22, 35, 42, 54, 64 in this example | 20 | 20 or 40 |
| Fitted rock wool with ROCKWOOL 800 conductivity | 18, 35, 54 in this example | 20 | 20 |

The 22 mm pipe section with 40 mm insulation is listed in the
[ROCKWOOL 800 product sheet, page 2, NRF 9411514](https://www.tekniskisolering.no/media/multicase/documents/dokumentasjon%20no_dk_se/rockwool%20hvac/r%C3%B8rsk%C3%A5l%20800%20med%20folie/produktblad%20-%20r%C3%B8rsk%C3%A5l%20800%20med%20tape.pdf#page=2).

The minimum is a lower bound. For example, a 28 mm copper pipe may
retain 9 mm of foam where the thermal design called for more than 6 mm.
The material and thickness on each pipe are in the properties workbooks.
[config.py](config.py) lists the dimensions and insulation minima for
checking those selections. Changing the reference list alone leaves the
modelled sizes unchanged.

### How the example assigns link properties

THAPPS [traces the paths](../../docs/input_workbooks.md#functional-classification)
in the INP and the network workbook. Shared pipes serving cold outlets stay
in cold-water distribution. Dedicated feeds to group and central mixers
belong to hot-water distribution, including their cold approaches.
Heaters, dedicated heater feeds, connections between heaters and the
return branch into the heater belong to production. The final heater
outlet supplies the distribution reference.

The school script uses the inferred role and pipe material to choose the
project velocity limit in [config.py](config.py). The six categories cover
cold and hot copper, intermittent cold branches, mixed PEX, mixed washbasin
outlets and the circulation return. The supplied cases need no per-link
exceptions. For another design, review these assumptions and, if needed,
edit `ROLE_OVERRIDES`, `DOMAIN_OVERRIDES` or `VELOCITY_OVERRIDES_M_S`.

Each run writes `resolved_links.csv` with the inferred assignments, limits,
inclined sections and reference outlet. Two columns give the straight
water-side section length (`pipe_length_m`) and continuous exterior
length (`exposed_length_m`). The latter is diagnostic. See the
[section rules](../../docs/input_workbooks.md#straight-pipe-sections)
to interpret them. The tables under
[tests/school_reference](../../tests/school_reference) allow developers to
check the original design link by link. The example runs without those tables.

The map layouts and presentation settings belong to the School figure
templates. The simulation does not read them. Each new batch writes its own
indexes, logs, results and JSON summaries.

Add `--include-s7x` when building maps or school dashboards from an
eight-case batch. The contribution analysis keeps its own case selection.

For detailed inspection, build [one generic dashboard per case](maps/README.md#individual-scenario-dashboards).
The school comparison maps cover multiple configurations. Each dashboard
shows the network, equipment and selected reports for one configuration.

## 3. Validate and test the installation

Check the school inputs without starting a simulation.

```console
python examples/school/feasibility/run.py --validate
python examples/school/assessment/run.py --validate
```

To try both simulations and build the design map, run the following
commands.

```console
python examples/school/feasibility/run.py --duration 2 --workers 2
python examples/school/assessment/run.py --duration 5 --workers 2
python examples/school/maps/build.py --only design
```

The short runs test the complete input and output path. They are too short
to establish design performance. The design map uses the current geometry
and workbooks and needs no simulation results.

### Try an alternative design

For example, edit the central mixing valve target in the `Valves` sheet
of `inputs/s3/network_properties_assessment.xlsx`. Check S3 alone without
running a simulation.

```console
python examples/school/assessment/run.py --cases S3 --validate
```

This reads only the selected assessment inputs and settings. For a design
check, edit `network_properties_feasibility.xlsx` and use the feasibility
launcher instead. Each check verifies that the selected model can be
prepared. Neither compares your choices with the reference configurations.
Developers can run [the school reference tests](../../tests/test_school_reference.py)
separately on an unedited copy. Changing a design may cause a reference
test to fail even when the new design is valid.

```console
python -m unittest tests.test_school_reference
```

## 4. Run the study

1. Complete the [feasibility checks](feasibility/README.md) and review the
   hydraulic, waiting-time and temperature outputs separately.
2. Run the [five-day assessment](assessment/README.md) for the selected designs.
3. Use [the map builder](maps/README.md) with a single completed batch.
4. Optionally run the [S0–S1 energy analysis](analysis/README.md) to estimate
   the contributions of circulation flow, relocation with revised pipe design
   and return insulation. It reads the assessment workbooks directly.

THAPPS creates the `results/` folders when you run each workflow.
A fresh clone contains the inputs and scripts. By default, the assessment
writes a dated batch under `examples/school/assessment/results/` and the
map builder writes the school comparison maps to `examples/school/maps/results/`.
Individual dashboards go in its `dashboards/` subfolder. Use `--output-dir`
to choose another destination. Keep the original inputs and software with
any results you archive.

### Reading the progress log

Each worker reports the water parcels in its own case. For example,
`1,277 parcels / 1,044 links (1.22 per link)` means that THAPPS is
tracking 1,277 parcels across 1,033 pipes and 11 heater sections. Each
link counts once, even during stagnation. Valves, pumps and the source
boundary are excluded. The mean is the current parcel count divided by
the number of these links.

Flow can split parcels and the solver can merge adjacent parcels.
More parcels can increase the work per step. A draw can also require
extra hydraulic solves. The time remaining (ETA) can therefore change
as demand varies, even if the number of links stays constant.

In the assessment and energy comparison, updates follow every 60 seconds
of simulated time. The fraction shows elapsed and total simulated seconds.
For example, `60/432,000 s` rounds to `0.0%` even though the simulation
has advanced. The ETA uses the average speed so far for that case.

## Interpreting the school model

The supplied pump runs at its INP speed of 1.0 when enabled. Source
heads are constant. When evaluating a draw with circulation running,
THAPPS retains the timing of demand patterns and the water withdrawal
at the supply reservoir. See [pressure recovery](../../docs/input_workbooks.md#pressure-reference-for-an-isolated-circulation-loop)
for the treatment of an isolated circulation loop.

The following sections explain how the example represents ambient
temperatures, pipe sections, heat traps and valve boundaries. These
assumptions affect both energy exchange and the temperatures seen by
mixing valves.

## Technical-room boundary

The ambient profile belongs to the incoming cold service. In S1 and S2 the
dedicated inlet carries it. In S3 through S6X the rerouted cold main approaches
the room through two 0.9 m links on the other side of the model node
`C_TECH_BOUNDARY`. The ambient temperatures are 26 °C inside the room and
21 °C beyond the transition. Moving outwards from the boundary, the first
three 0.5 m bands use 23.8, 23.0 and 21.8 °C. Weighting each part by length
gives 23.4444 and 21.6667 °C for the two links. Both network workbooks use
the same ambient values for any given layout.

## Plan coordinates and pipe inclination

The school INP files use 100 drawing units per metre on both plan axes.
[config.py](config.py) sets `MAP_UNITS_PER_METRE = 100` for all seven
configurations in both workflows. THAPPS converts each horizontal span to
metres before calculating inclination from the elevation difference.
Elevations, physical pipe lengths and the map layouts are already in metres.

THAPPS detects the two continuous inclined sections in each of S2 through
S7X from the network geometry. They comprise 20 and 27 elements respectively.
S0 and S1 have no grouped inclines. The solver still uses the scaled angle
of every individual pipe, including the two heater connections.

### Inclined heat traps

For each grouped descent, the entrance approximation applies from its
upper end until the centreline has fallen by one internal diameter.
For a straight run at angle θ above horizontal, the corresponding
distance along the pipe is D / sin(θ), limited to the run length.
The solver interpolates the elevation drop within the crossing link.

| Crossing link | S2 | S3 through S7X |
|---|---:|---:|
| `FI_L018`, third link from the top | 60.05% | 60.05% |
| `MM3_08_01-FTV2_TOP`, first link from the top | 40.57% | 64.66% |

The percentages give the part of that link's water volume inside the
entrance. Each side has its own moving water and stationary wall state.
Ordinary buoyancy rules apply beyond the boundary. Conduction continues
across it. There is one hydraulic link and one set of link-level results.
Reversing the flow leaves the boundary and both wall sections in place.

Water can cross several links in one transport interval. When a parcel
spans the fixed boundary, THAPPS divides it there before assigning the
age and history of the water retained on each side. Within a merged
parcel, age is the volume-weighted mean. Exposure extremes retain their
associated treatment values. A link mean can therefore hide differences
between the two sections.

The solver integrates heat rates over the accepted time intervals.
A 0.2 s interval accounts for one fifth of the energy of a 1 s interval
at a constant rate. Both sections retain their full physical volumes.
For timestep control the solver weights absolute temperature changes
by heat capacity over the original link, separately for water and wall.
Small volumes therefore have proportionally less influence. With
`equilibrium_scaled`, the solver uses the larger of 0.1 K and the
estimated temperature change towards local equilibrium as the allowance.
During a rapid draw this can permit changes well above 0.1 K. The check
controls the size of an update. To assess accuracy during local transients,
compare results at shorter timesteps.

### Thermal correlations

The two diagonal heater connections, `HP_<layout>_17_000` and
`HP_<layout>_18_000`, are inclined by 46.40° and 43.53° above horizontal.
Inclination affects buoyancy and radial heat transfer. For air-exposed
pipes at least 30° above horizontal, the solver uses Equation (23)
across the full Rayleigh range and applies Equation (21) for curvature.
Equation numbers refer to [Vargas et al. (2025)](https://doi.org/10.2166/hydro.2025.023).

For radial heat transfer inside the pipe, THAPPS adds the natural and
forced heat transfer coefficients at every velocity. The two terms use
the same estimate of the wetted surface temperature. At zero flow the
model retains the forced correlation's limiting value of Nu<sub>D</sub>
= 3.66. This extrapolation gives a finite contribution to the water film
without moving water through the pipe.

For each parcel, THAPPS calculates Re = |*u*| *D* / ν using the mean
flow speed and the kinematic viscosity of water at its bulk temperature.
Re stays fixed while the solver estimates the surface temperature. The
solver recalculates Re on the next call. The Grashof and Prandtl numbers
and the thermal conductivity of water use the updated film temperature.

THAPPS uses the developing-flow expression up to Re = 2,300 and the
Dittus–Boelter expression from Re = 10,000. In between, the solver
interpolates linearly between the two endpoint Nusselt numbers at the
same film properties. The interpolation follows the principle discussed
by [Gnielinski (2013)](https://doi.org/10.1016/j.ijheatmasstransfer.2013.04.015).
The endpoint correlations and bounds are those chosen for THAPPS.

The forced coefficient is *h* = Nu<sub>D</sub> *k* / *D*. Its developing
term uses *D* / *L*, where *D* is the internal diameter and *L* is the
full straight pipe length. The natural coefficient inside the pipe uses
*D* below 30° from horizontal and *L* from 30° upwards. The solver retains
the local inclination, parcel contact area and conduction distances.
Axial buoyancy and the axial Richardson test use the smaller internal
diameter at each interface.

The [developer tests](../../tests/test_properties.py) check both the
single-parcel and vectorised calculations.

### Stationary pipe walls

The school example selects `separate_pipe_wall=True` and implicit heat
exchange. Each thermal section with a positive wall thickness carries
one stationary wall temperature. An ordinary pipe has one section unless
the buoyancy boundary falls inside it. Its heat capacity is the product of material
density, specific heat and wall volume. Each moving water parcel carries
only its water heat capacity. The two media conduct heat axially through
their respective cross-sections. The school example uses the Richardson
number only for axial buoyancy exchange in the water. At a flowing
interface, exchange requires Ri > 0.1 and a favourable orientation.
At a stagnant interface only the orientation test applies. Stable
vertical stratification suppresses buoyancy exchange in both cases.

The wall node divides the cylindrical wall resistance in half. Each
parcel exchanges heat through the water film and the inner half of its
share of the wall. Heat passes from the wall to the room through the
outer half, any insulation and the surrounding solid or air film.
Water-to-wall exchange cancels in the combined energy balance. The
radial energy tables report exchange at the outer boundary.

At each water–wall contact, THAPPS weights the initial and final
temperature differences to account for the rapid change during a draw.
The exponential weighting gives the exact decay for an isolated parcel
and wall with constant properties. It approximates the exchange when
several parcels share a wall or other heat paths are active. The step
check uses the total water heat capacity touching each wall section
so that splitting identical water into parcels preserves the contact
allowance. Each parcel retains its own heat capacity in the energy balance.

The contact area follows each parcel's length. For the air film the
characteristic length is the outside diameter below 30° and the local
stationary section length from 30° upwards. The longer `exposed_length`
reported by the geometry routine is available for inspection only.

For a parcel covering 20% of the wall, the inner-film iteration uses
20% of 0.01 W, or 0.002 W. The wetted surface temperature can vary
along the section. All parcels share one exposed surface, on the outside
of the insulation where present. The outer iteration uses 0.01 W for
the whole section. Each iteration has a limit of 101 evaluations.

When hot water enters a cool pipe, the wall warms during the heat
step. To estimate the outside film coefficient, THAPPS predicts the mean
wall temperature using the water contacts, wall heat capacity and initial
axial heat flow into the wall. It then solves for all parcel and wall
temperatures together. The room heat reported in the results uses the
same weighted wall temperature as the energy balance. The exposed
surface temperature at the end of the step is a separate estimate.

If an inclined section starts at room temperature, a neighbouring pipe
can warm it through axial conduction. When the predicted mean is
indistinguishable from room temperature and the coupled solution shows
a difference, THAPPS recalculates that film once and repeats the heat
balance for the same interval. This adds no hydraulic solve. If the
thermal step is shortened, the prediction uses the shorter duration.

Water and wall are each lumped over their respective volumes. The solver
moves water before applying heat exchange over the accepted interval.
A very short transit can therefore remain sensitive to time step and
mesh. Existing chunk tables retain bulk water and heat results. The
simulation keeps the wall state in memory and the design snapshot saves
it for each thermal section. No additional input table is required.

### Junctions and valves

At a tee, only the end parcel of each branch touches the junction.
THAPPS calculates axial conduction separately through the water and
through the stationary pipe material. Each path conserves energy
without storing heat at the junction. The [wall tests](../../tests/test_pipe_wall.py)
compare this calculation with an independent solution for a mixed
copper and PEX tee.

Pumps and mixer valves have zero modelled volume. When EPANET reports
a closed FCV, that inlet carries no advected water and THAPPS suppresses
buoyancy exchange through it. The model retains axial conduction through
the water and pipe material across the connection. An open inlet with
zero flow can still exchange heat by buoyancy when the orientation and
flow criteria allow it. To compare the two sides of a mixer, inspect
the temperatures of the adjoining pipes.

For a [check valve](../../docs/input_workbooks.md#axial-heat-exchange-at-a-valve),
THAPPS takes the second node in the INP pipe definition as the seat.
If the cold-feed check valve closes at the return junction, the full
cold-feed pipe remains upstream of the seat. The return and the other
branches at the junction can still exchange heat with each other.

## Reusing the school example

| Material | Licence |
| --- | --- |
| THAPPS code, school scripts and original viewer code | [BSD 3-Clause](../../LICENSE) |
| School data in `inputs/`, the network layouts in `maps/layouts/` and original school map content distributed with the study | [Creative Commons Attribution 4.0 International](CC-BY-4.0.txt) |

When sharing or adapting the school data and map content, credit the
creators, identify the version or dataset you used, include the
[CC BY 4.0 link](https://creativecommons.org/licenses/by/4.0/) and
describe your changes. The [software citation](../../CITATION.cff)
identifies THAPPS. Use the study archive's own citation for the published
data and maps.
