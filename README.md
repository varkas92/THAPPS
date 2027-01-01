# <img src="docs/thapps.svg" width="38" height="38" align="absbottom" alt=""> THAPPS

**Open source** · [BSD 3-Clause licence](LICENSE) · [How to cite THAPPS](#citation-and-reuse)

**THAPPS is a Python package for simulating water systems in buildings.** The Thermo-Hydraulic Analyser for Premise Plumbing Systems uses [WNTR](https://github.com/USEPA/WNTR) to run [EPANET 2.2](https://www.epa.gov/water-research/epanet) for the hydraulic calculations. THAPPS couples the resulting flows with its heat transfer model and adjusts thermostatic mixing valves as inlet temperatures change.

**The network dashboard is the main way to view the results of a THAPPS run.** Explore [saved results in your browser](#explore-a-five-day-school-simulation) without installing anything. To simulate your own network, install the package and supply your model files.

**[Install THAPPS](#get-started)** · **[Run your own network](#run-your-own-network)** · **[Try S0](#try-the-school-example)** · **[Open your results](#find-and-open-a-saved-run)**

## Why THAPPS was developed

THAPPS was developed as part of **SESSILE**, a research project led by SINTEF in collaboration with the Norwegian University of Science and Technology (NTNU) and other partners. The Research Council of Norway supported SESSILE through project 328697.

SESSILE investigated how to design and operate building water systems to improve water safety by limiting conditions that favour *Legionella* growth. THAPPS helps designers assess the energy implications of these choices. For example, they can compare how different hot-water circulation rates affect return temperature, heat loss from pipes and energy supplied by the pump.

**[Explore SESSILE at SINTEF (in Norwegian)](https://www.sintef.no/prosjekter/2021/sessile/)** · [Related publications in English](#related-publications)

<a id="explore-a-five-day-school-simulation"></a>

## Explore the five-day S0 school example

Both dashboards read the **same completed simulation** of 909 pipes. A **saved report** is a snapshot of the whole network at one reporting time. It includes values such as pipe flows, water temperatures and node pressures. The five-day example saves one report per second, giving 432,001 reports including the initial state. Changing the map, clock or plots changes what you see. The saved results stay the same.

| Open in your browser | What you can do |
| --- | --- |
| **[Standard S0 dashboard](https://varkas92.github.io/THAPPS/school/S0-standard.html)** | See the output to expect from a local run. Explore maps and plots, open the general **Guide** or export readings as CSV. |
| **[Guided S0 tutorial](https://varkas92.github.io/THAPPS/school/S0-guided.html)** | Learn to use the dashboard. Choose **01a → Steps** to practise selecting pipes, choosing variables and zooming into a draw. The tutorial adds instructions and shortcuts to the same results. |

**[Run S0 locally](examples/school/README.md#try-the-example)** · [Compare your results with the standard dashboard](examples/school/README.md#compare-your-results) · [Read the tutorial](https://varkas92.github.io/THAPPS/school/S0.html) · [Use the saved results offline](examples/school/README.md#offline-use)

## Get started

[Download the source ZIP](https://github.com/varkas92/THAPPS/archive/refs/heads/main.zip) and extract it, or clone the repository. Open a terminal in the folder that contains `pyproject.toml`, `thapps/` and `examples/`. Use **Python 3.11 or 3.12**. You can go straight from installation to [your own network](#run-your-own-network).

### Install THAPPS

Create a dedicated environment once. Choose the commands for your system and keep the same terminal open.

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

If `py` is unavailable, use `python -m venv .venv` with a supported Python, or call that interpreter by its full path. For Python 3.11, use `py -3.11`. If PowerShell blocks activation, select the environment for this window with `$env:Path = "$PWD\.venv\Scripts;$env:Path"` from the repository root. This leaves the Windows execution policy unchanged.

**macOS or Linux**

```bash
python3.12 -m venv .venv
source .venv/bin/activate
```

Use `python3.11` if that is your installed version.

**On either system**, confirm that the Python path points into `.venv`. Install THAPPS and its [dependencies](requirements.txt), then check the installation with the supplied inputs. The installation command reads the requirements automatically.

```console
python -c "import sys; print(sys.executable)"
python -m pip install -e .
python -m pip check
python examples/school/run.py --validate
```

The last command reads the S0 inputs and checks the network classification without starting the simulation. Look for **920 links** and **432,001 saved reports planned**. Keep this source folder in place because the editable installation uses it. When you open a new terminal, activate the environment again from this folder before switching to your project.

### Try the school example

For a quick check, run the first two simulated minutes from the repository root.

```console
python examples/school/run.py --duration 120
```

When the console prints **Open dashboard**, open the file it names. On Windows, double-click `Open S0 dashboard.cmd` in `results/school/<timestamp>/S0/`. This short run saves 121 reports and lets you try the standard viewer.

To reproduce the **[five-day S0 dashboard](https://varkas92.github.io/THAPPS/school/S0-standard.html)**, keep the original [S0 inputs](examples/school/inputs) and [settings](examples/school/config.py). Allow at least **50 GiB** of free disk space, keep the computer awake and expect the calculation to take many hours.

```console
python examples/school/run.py
```

The [school README](examples/school/README.md#try-the-example) explains the input files, [how to check the five-day results](examples/school/README.md#compare-your-results) and where to find the tutorial. The local run produces the standard dashboard. Open the tutorial online for the extra instructions and shortcuts.

## Run your own network

Use the same two scripts for your building. **Edit `config.py` and the three inputs, then run `run.py`.** The following example uses a project folder called `hospital` and a case called `Baseline`. Choose names that suit your work. If your project already uses Python, you can [call THAPPS directly](#advanced-use-in-python) with the same inputs and no configuration file.

### 1. Set up a project folder

Create a new folder called `hospital` beside the THAPPS repository. Copy [run.py](examples/school/run.py) and [config.py](examples/school/config.py) into it. Create an empty `inputs` folder inside `hospital`. Keep the school files intact for comparison.

<details>
<summary>Commands to create this folder from the repository root</summary>

Use a new name if `hospital` already exists. These commands leave the terminal in the new project folder with your THAPPS environment still selected.

**Windows PowerShell**

```powershell
& {
    $ErrorActionPreference = 'Stop'
    New-Item -ItemType Directory -Path ..\hospital | Out-Null
    New-Item -ItemType Directory -Path ..\hospital\inputs | Out-Null
    Copy-Item -LiteralPath .\examples\school\run.py, .\examples\school\config.py -Destination ..\hospital
    Set-Location ..\hospital
}
```

**macOS or Linux**

```bash
mkdir ../hospital && mkdir ../hospital/inputs &&
cp examples/school/run.py examples/school/config.py ../hospital/ &&
cd ../hospital
```

</details>

### 2. Supply the three inputs

Use the [S0 files](examples/school/inputs) to see the expected layout, column headings and units. Replace the network data with your own. The [input guide](docs/input_workbooks.md) explains each field. The filenames below link to working S0 files.

| File in your project | What to prepare |
| --- | --- |
| [`inputs/network.inp`](examples/school/inputs/network.inp) | EPANET network, hydraulic data and plan coordinates. Use [Darcy–Weisbach and absolute roughness](docs/input_workbooks.md#hydraulic-settings-and-diagnostics). |
| [`inputs/network_properties.xlsx`](examples/school/inputs/network_properties.xlsx) | [Pipes](docs/input_workbooks.md#pipes) for construction and starting temperatures, [Patterns](docs/input_workbooks.md#patterns) for demands and pump requests, and [Valves](docs/input_workbooks.md#valves) for thermostatic mixers. |
| [`inputs/physical_properties.xlsx`](examples/school/inputs/physical_properties.xlsx) | [Property tables](docs/input_workbooks.md#physical-properties) for water, air and each pipe material. Reuse the supplied tables if they apply to your model. |

Match identifiers exactly, including capitalisation. Enter temperatures for the start of your simulation in the workbook. Start demand patterns at zero elapsed seconds. If your system has no mixers, keep the headers in the Valves sheet and leave its data rows empty. See the [mixer and heater diagrams](docs/interactive/README.md) for connection examples.

<a id="project-configuration"></a>

### 3. Configure the run

Replace the **entire contents** of your copy of `config.py`. This avoids carrying over S0's plan scale, clock and measurement links.

**Shortest setup.** With the three filenames above, coordinates in metres and a common source temperature in the workbook, only the duration is required. This one-line file runs 30 minutes with the default five-second interval.

```python
DURATION_S = 1800
```

Choose a shorter interval if the network changes faster. For example, add `TIME_STEP_S = 1` for one-second reports. With only the duration set, the case is `Baseline` and the output goes to `results/hospital/<timestamp>/Baseline/`. The [settings reference](docs/input_workbooks.md#configure-your-project) lists the defaults.

**Full template.** The example below shows every project setting for a one-day simulation. Keep only the lines you need. Use [the original S0 configuration](examples/school/config.py) to reproduce the school run.

```python
PROJECT = None                 # Use the folder name, here "hospital".
CASE = "Baseline"              # Case folder and dashboard filenames.
LABEL = "Hospital building"    # Description in the dashboard title.
RESULTS_ROOT = "results"
FREE_SPACE_RESERVE_GIB = 10.6
INP_FILE = "network.inp"
NETWORK_PROPERTIES_FILE = "network_properties.xlsx"
PHYSICAL_PROPERTIES_FILE = "physical_properties.xlsx"

DURATION_S = 24 * 60 * 60
TIME_STEP_S = 1
CLOCK_START = "06:00"
SOURCE_TEMPERATURE_C = None   # Use the common source_T in Pipes. See below.
PLAN_UNITS_PER_METRE = 1

# The pump schedule stays in Patterns. These three rules are explained below.
CIRCULATION_MODE = "demand_compensated"  # Or "additive" or "idle_only".
CTMI_CARDINAL_C = (9.7, 38.5, 48.3)       # Minimum, optimum and maximum in °C.
HEATER_BOUNDARIES = None      # For the flow table, see the complete example below.
```

#### Choose the circulation mode

Enter each pump's scheduled flow in L/min in **Patterns**. `CIRCULATION_MODE`
sets how THAPPS adjusts that flow during a draw. The choice applies to all
scheduled pumps. With no scheduled pump, omit this line. If you omit it
with a scheduled pump, THAPPS uses `demand_compensated` for mixer-fed
circulation and `additive` for a standalone schedule.

**What counts as hot-water demand?** For each circulation loop, add direct
draws from that loop and the hot portions requested by the next mixers
downstream. In S0 these are the six local mixers. A separate cold tap adds
zero. A tap drawing 6 L/min through a local mixer that takes 2 L/min from
the hot loop and 4 L/min from cold adds **2 L/min**.

Suppose the pump schedule is **4 L/min**. Each row shows the pump request.

| `CIRCULATION_MODE` | No draw | Cold only | 2 L/min hot demand | 4 L/min or more hot demand |
| --- | ---: | ---: | ---: | ---: |
| `"demand_compensated"` (S0) | 4 | 4 | 2 | 0 |
| `"additive"` | 4 | 4 | 4 | 4 |
| `"idle_only"` | 4 | 4 | 0 | 0 |

- **Demand compensated** subtracts the loop's hot-water demand from the scheduled flow, down to zero.
- **Additive** keeps the scheduled request throughout the draw. Use it for a standalone pump with a workbook schedule.
- **Idle only** pauses circulation whenever that loop has hot-water demand. Cold-only draws leave circulation running.

In the 2 L/min example, S0's rule gives a pump request of 2 L/min. The
central mixing valve must supply 4 L/min in total. It then divides this
flow between its own hot and cold inlets using their current temperatures.
Its hot inlet alone cannot tell you the demand from the fixtures.

A scheduled zero stops the pump in every mode. For `demand_compensated` and
`idle_only`, list each pump in the `supplies` cell of one mixer on **Valves**,
with at most one scheduled pump per mixer. EPANET determines the delivered
flow. See the [worked schedule and night shutdown](docs/input_workbooks.md#pump-commands-and-inp-patterns).

#### Where the source temperature comes from

**A source temperature is always required.** `SOURCE_TEMPERATURE_C = None`
tells THAPPS to read the reservoir temperature from the **Pipes** sheet.
Use the setting that matches your water supply.

| What is in the network workbook? | What to put in `config.py` |
| --- | --- |
| One boundary row or several with the same `source_T (°C)` | Leave `SOURCE_TEMPERATURE_C = None`. S0 reads 6 °C from `SRC_CONNECTOR`. |
| No boundary rows, for example a reservoir connected directly to a pipe | Enter the reservoir temperature, for example `SOURCE_TEMPERATURE_C = 7.0` for 7 °C. |
| Boundary rows with different temperatures | Specify the reservoir default explicitly. Each connector keeps its own `source_T`. |

`source_T` describes incoming water. `initial_T` describes water already
in a link at the start. Keep `source_T` on every boundary row even when
you set the reservoir default. Use `python run.py --validate` to see the
resolved reservoir value and its source.

#### Which pipes does the flow table measure?

Under the maps, the dashboard has three collapsible tables. Only the
middle one uses `HEATER_BOUNDARIES`. This setting identifies the pipes
where THAPPS reads flows and accumulates volumes. It has no effect on
the simulation.

| Table | How THAPPS fills it |
| --- | --- |
| **Heater details** | Automatically from the geometry of the heaters in the model. |
| **Hot-water system flows and volumes** | From the measurement links in `HEATER_BOUNDARIES`. S0 supplies seven measurements for its fresh water, circulation and mixing valve. |
| **Energy input and heat transfer** | Automatically from heater, pump and pipe results. It needs no flow measurement links. |

**If you include this table, only `fresh` and `outlet` are required.**
For a single heater, use the cold feed and the hot outlet. For heaters
in series, use the first inlet and the last outlet. The water passes
through each heater in turn, so summing the inlets would count it repeatedly.

**Check the flow direction.** For every selected link, the INP start node
must be upstream of its end node in the intended direction of flow.
Run `python run.py --validate` to see the two nodes for each link.
A circulation return points **towards** the heaters or mixer. THAPPS uses
the recorded flow, so a reversal subtracts from the accumulated volume.

##### A complete example

This example shows every supported measurement. The labels next to the
letters are example link IDs. The filled markers **A** and **B** are
required. Use the other locations only when they apply to your network.
A dot marks a junction. Crossing pipes without a dot are separate.

![Measurement links for three heaters in series. Fresh supply enters at A and leaves the bank at B. A bypass and circulation return feed the central mixing valve.](docs/heater_measurements.svg)

Replace `HEATER_BOUNDARIES = None` in `config.py` with the following
block. Keep the field names on the left. Replace the IDs on the right
with your own. Delete any optional rows you do not need.

```python
HEATER_BOUNDARIES = {
    # Required when the table is included
    "fresh": "ColdFeed",                 # A  Fresh supply to the first heater
    "outlet": "BankOutlet",              # B  Outlet of the last heater

    # Fresh bypass and central thermostatic mixing valve (TMV)
    "bypass": "FreshBypass",             # C  Before the return joins
    "central_tmv_outlet": "MixedOutlet", # D  Mixed water leaving the TMV

    # Circulation
    "circulation_return": "CommonReturn", # E  Total return before the split
    "return_to_heaters": "ReturnToBank",  # F  Branch returning to heater 3
    "return_to_tmv": "ReturnToMixer",     # G  Branch returning to the TMV

    # Optional direct measurements
    "central_tmv_hot": "MixerHotIn",     # H  Hot inlet at the TMV
    "central_tmv_cold": "MixerColdIn",   # I  Cold inlet after the junction
    "distribution": "EastSupply",        # J  Separate distribution branch
}
```

- **Heaters only.** Keep A and B. Use one ID for a single path. For
  separate parallel feeds, list their IDs in one row, for example
  `"fresh": ["EastFeed", "WestFeed"]`. Include each feed once.
- **With a bypass.** A + C gives the combined fresh supply. Measure C
  before G joins it so that circulating water is excluded.
- **With circulation.** E measures the total. F and G show its split.
  A return joining heater 3 can make B greater than A.
- **At a central TMV.** In this layout H carries B and I carries C + G.
  You can omit H and I here. Specify H if B also supplies another path.
  Specify I if C and G do not describe the whole cold inlet, for example
  with a bypass and no circulation. D measures the mixed outlet.
- **For a separate branch.** J measures the east branch alone. Its flow
  is already part of D. Omit J if this additional reading is unnecessary.

[See the seven S0 entries](examples/school/config.py) and
[how the school example uses A–G](examples/school/README.md#heater-measurements).
For a network without this table, leave `HEATER_BOUNDARIES = None` or omit
the setting. The other tables, link plots and CSV exports remain available.
See [the measurement reference](docs/input_workbooks.md#system-flows-and-volumes)
for the Python API, JSON format and volume calculations.

#### Check the other project settings

- **Change the filenames** if yours differ. The runner looks inside `inputs/` beside `run.py`. Keep the quoted text and file extensions when editing the names.
- **Check the scale.** For a plan in centimetres set `PLAN_UNITS_PER_METRE = 100`.
- **Set the original CTMI curve.** `CTMI_CARDINAL_C` sets the [exposure indicators](#how-to-read-the-exposure-indicators) for bulk water and the pipe wall. The [TLRP calculation](docs/input_workbooks.md#tlrp-source-and-saved-parameters) uses a separate curve in THAPPS.

### 4. Check the inputs and run

Use the same Python environment. From the folder containing **your** `run.py` and `config.py`, first run the check.

```console
python run.py --validate
```

Check the link count, planned reports, circulation rule (if shown), reservoir temperature, plan scale, flow table measurements and output location. The one-line configuration gives **361 reports** with the five-second default. The one-day template at one-second intervals gives **86,401 reports**, including the initial state. Check the [free disk space](#estimate-disk-space-before-a-long-run) for that drive. Validation creates no result files. For a brief simulation before the full run, use `python run.py --duration 120` if your configured duration is at least 120 seconds. A full run starts afresh, in its own dated folder.

When ready, run the full duration in `config.py`.

```console
python run.py
```

Leave the terminal open through simulation **and** dashboard generation. THAPPS calculates hydraulics and temperatures together, saves the histories and prepares the viewer automatically. Wait for **Open dashboard** after the final progress message.

## Find and open a saved run

For this example, look in **`results/hospital/<timestamp>/Baseline/`** under the directory where you launched the command. Set an absolute path such as `RESULTS_ROOT = "D:/THAPPS-results"` to use another drive.

| Part of the result | Where it comes from |
| --- | --- |
| `results/` | `RESULTS_ROOT` in `config.py` |
| `hospital/` | The folder containing `run.py` when `PROJECT = None`. Set `PROJECT = "WestWing"` to override it. |
| `<timestamp>/` | The computer's UTC date and time when the run starts. Each simulation gets a fresh folder. |
| `Baseline/` and `Baseline.html` | `CASE`. Changing an input filename leaves this name unchanged. |
| **Baseline · Hospital building** | `CASE` and `LABEL`, shown together in the dashboard. |

For a one-off destination, `python run.py --output-dir "../trials"` creates `../trials/<timestamp>/Baseline/`. The option replaces the entire `results/hospital/` prefix.

### Choose the right file

| Inside the case folder | What to do |
| --- | --- |
| **`Open Baseline dashboard.cmd`** | Double-click on Windows to open the standard dashboard. |
| `dashboard/` | Keep this folder together when moving the viewer to another computer. |
| `supporting_data/` | Keep `progress.log`, raw histories and diagnostics for further processing or rebuilding the viewer. |

On macOS or Linux, open a terminal in `dashboard/` and run `python Baseline.viewer.pyz` for this example. Leave it open while viewing. If `dashboard/` contains only an HTML file, open it directly. Short runs can fit in one file depending on network size and report count.

Select a pipe on the network map and choose **Plot time series** to examine its history. Select **CSV** on a plot to export the readings. The built-in **Guide** explains the controls. The [guided S0 tutorial](https://varkas92.github.io/THAPPS/school/S0-guided.html) shows how to apply them to a completed run.

If you used `run.py` and the dashboard fails to open, check `supporting_data/progress.log`. Keep the matching files from that run together. If generation failed after the solver finished, [export a new viewer](docs/input_workbooks.md#open-an-offline-dashboard) from the saved data. Archive the whole case folder, the inputs and the code for reproducibility.

## Estimate disk space before a long run

For a new network, allow about **150 bytes per link per saved report** for the standard outputs. To estimate free disk space for a long run, use the same time units for the duration and the reporting interval.

$$
\text{Output allowance (bytes)} \approx 150 \times \text{links} \times \frac{\text{duration}}{\text{reporting interval}}
$$

- **Links** are the pipe and heater elements counted by THAPPS. Use the count printed by `python run.py --validate`, or the second number in `parcels/links` during the simulation.
- **Reporting interval** is `TIME_STEP_S` in `config.py`. For the exact report count, divide `DURATION_S` by `TIME_STEP_S`, round up and add one for the initial state. THAPPS saves the final state even if the last interval is shorter. For example, a 12-second run with a five-second step saves reports at 0, 5, 10 and 12 seconds.
- **Free disk space** includes the output allowance plus working space. Divide bytes by 1,073,741,824 to get GiB. We suggest leaving another 12 GiB free on the drive, counted once if several runs share it.

For example, 1,000 links over five days (432,000 seconds) at one-second intervals give an allowance of about 60.35 GiB for outputs. With working space, plan for **about 73 GiB free**.

Eight five-day runs at one-second intervals used 96–124 bytes per link per report for compressed histories and dashboards. The 150-byte allowance leaves room for supporting files and variation in compression. It is a planning estimate. For very different networks or intervals, measure a representative shorter run first. For [S0](examples/school/README.md#try-the-example), use the guidance based on its measured output.

**RAM is separate.** THAPPS writes histories in blocks of up to 120 reports by default. RAM also depends on the network, moving water parcels, dashboard indexing and concurrent runs. A longer run can use much more disk space without increasing RAM in the same proportion.

## How to read the exposure indicators

Mean water age measures how long the water has been in the system. Two
parcels of the same age can have very different temperature histories.

The **Cardinal Temperature Model with Inflection (CTMI)** assigns a weight
between zero and one using minimum, optimum and maximum temperatures.
One hour at half the maximum weight contributes 30 equivalent minutes.
See [Rosso, Lobry and Flandrois (1993)](https://doi.org/10.1006/jtbi.1993.1099)
for the model. The example uses a composite set of temperatures informed by
[Ortiz et al. (2026)](https://doi.org/10.1016/j.watres.2026.126280).
The three values are a THAPPS modelling choice.

| Indicator | What it follows | How to interpret it |
| --- | --- | --- |
| Temperature-weighted pipe-wall exposure (TWPE) | The wetted surface of a pipe | Local contributions are weighted by contact area and duration. Replacing water leaves the accumulated exposure in place. |
| Temperature-weighted bulk-water exposure (TWBE) | Each moving parcel of water | Exposure travels with the parcel. The value at a pipe can decrease when water is replaced. |
| Thermal log-reduction potential (TLRP) | A surface or a water parcel, as labelled | A separate temperature response accumulates potential log₁₀ reductions. Divide by elapsed days for a daily average. |

**Where TLRP comes from.** THAPPS uses the thermal results in
[Cervero-Aragó et al. (2015), Table 4 and accompanying text](https://doi.org/10.1371/journal.pone.0134726).
THAPPS defines how to accumulate this potential along a temperature history.
The [source and saved parameters](docs/input_workbooks.md#tlrp-source-and-saved-parameters)
explain the adopted values and link to [`thapps/indicators.py`](thapps/indicators.py).

These are modelled indicators. They cannot establish water safety or measured
microbial concentrations.

### Inspect the pipe wall and surface indicators

Every saved project records the mean wetted-wall temperature of each
ordinary pipe at each report, with TWPE and TLRP integrated by the solver.
THAPPS models the wall separately from the bulk water. The dashboard label
**original run CTMI** refers to the three temperatures in `CTMI_CARDINAL_C`
when the run was saved. The example uses 9.7, 38.5 and 48.3 °C for both
the wall and the water. The dashboard lets you explore another curve
while retaining the original values.

Changing `CTMI_CARDINAL_C` for a new run changes the weights used for TWBE
and TWPE. Trying a different CTMI in **TWPE tools** adds a static comparison
to the open dashboard. Both leave the TLRP calculation unchanged.

Under **Variables → Links**, select the same pipe for bulk water and inner
wall temperature. Zoom in to individual reports and hover over a curve to
read the difference. For the surface indicators, use these views.

| Quantity | Static | Dynamic, from the start to the map clock | Link plots |
| --- | --- | --- | --- |
| TWPE · original run CTMI | Total equivalent time and share of the whole run | 100 × cumulative equivalent hours / elapsed hours, coloured from 0 to 100% | Switch between Eq. time and % elapsed |
| TLRP · inner surface | Mean daily TLRP over the full run, with cumulative log₁₀ in parentheses | Cumulative log₁₀ divided by elapsed days, with cumulative log₁₀ in parentheses | Switch between log₁₀ and log₁₀/day |

Dynamic readings include the cumulative total in parentheses. The ratios
start at the first report after time zero and include partial days. At
the final report the two maps give the same daily TLRP for each pipe.

Use **Colour max** to adjust a continuous scale and **Full scale** to reset it.
For **Radial heat rate**, a positive magnitude sets equal limits on either
side of zero. Negative values show loss to the room and positive values show
gain from the room. Both TLRP maps share a limit. **Peak** uses the
highest running average across all pipes and reports. If an early peak
obscures differences between pipes at the end, choose **Final** to use
the highest full-run daily average. When the two limits coincide the menu
shows one option. A numerical limit saturates the colour of every pipe
at or above that value. Rankings, readings and filters keep their values.

**Total TWPE** accumulates at the pipe surface. **Peak TWBE** is the
highest exposure carried by water in the pipe during the run, using the
selected reference. On maps and in rankings, equivalent time rounds to the
nearest second (`HH:MM:SS`). Hours continue past 24. A positive duration
that rounds to zero appears as `<00:00:01`. Plot tooltips can show
hundredths of a second. CSV exports retain numeric equivalent hours.

Use **TWPE tools** to add a comparison to Static. The 4 and 12 log₁₀/day
presets and the custom limit filter hot distribution pipes for that comparison.
The filter starts off. It selects pipes using their recorded TLRP. It leaves
the response curve, saved results, Dynamic map and link plots unchanged.

The plots open in cumulative units. Changing the plot window keeps the
denominator anchored to the start of the run. For example, 2 log₁₀ at the
end of day 2 is 1 log₁₀/day. If the total stays at 2 through day 4, the
average at that point is 0.5 log₁₀/day. Each report is converted before
the viewer finds the minimum and maximum in a time bin. A long normalised
plot may therefore need to read more of the selected series than a plot of
the precomputed cumulative ranges.

### Sharing results

Copy the dashboard directory as a unit. A self-contained HTML is enough
for a run that fits in one block. For a larger run keep the HTML, indexed
results and launchers together. Copy the entire folder or [prepare a checked set of parts](docs/input_workbooks.md#share-a-dashboard-without-rerunning-the-simulation).
Keep the appropriate licences and credits with the shared files.

## Match the workbook to the network

Use the [interactive mixer and heater guide](https://varkas92.github.io/THAPPS/school/mixers_and_heaters.html)
to follow the flow split and check a heater volume. The [offline copy](docs/interactive/README.md)
comes with the source code.

Use the same identifiers, including capitalisation, in the INP and workbook.
For a mixing node named `MixEast`, enter `MixEast` in the Valves sheet and name
its inlet FCVs `VH_MixEast` (hot) and `VC_MixEast` (cold).
The [two-mixer example](docs/input_workbooks.md#one-parent-mixer-and-one-child)
shows how to write the `supplies` lists and the corresponding flow patterns.

For a heater named `StoreA`, mark each member as `heater` in the Pipes sheet.
Group the links as `StoreA__inlet`, `StoreA__body` and `StoreA__outlet`.
The nodes `StoreA_bottom` and `StoreA_top` define its height. The **sum of
the member water volumes** should match the heater's usable water volume.
See [how to check the volume](docs/input_workbooks.md#check-the-usable-water-volume)
and the [worked school example](examples/school/README.md#check-the-school-heaters).

See [identifiers and equipment](docs/input_workbooks.md#identifiers-and-equipment)
for the matching rules, the single-link heater case and the treatment of
standalone valves. The school uses its own names for demand points.

## Advanced use in Python

The [standard project workflow](#run-your-own-network) uses `run.py` to read `config.py`, add a timestamp and log progress. If you are embedding THAPPS in another Python program, you can call `load_model` and `model.run` directly. These calls use the arguments you supply. They do not read a neighbouring `config.py` or add the runner's project and timestamp folders.

### Save a run for your own network

Suppose the three files below are in your project's `inputs/` directory.
This example assumes a common source temperature in the workbook. See the [input guide](docs/input_workbooks.md#python-api) for alternatives.

```python
from thapps.coupled import load_model

model = load_model(
    "inputs/my_network.inp",
    "inputs/network_properties.xlsx",
    "inputs/physical_properties.xlsx",
)
run = model.run(duration_s=1800, time_step_s=1, results_dir="results")
print(run.dashboard_opener)
```

Run this script from the project directory. For each independent run,
load the model again. The first call saves `results/my_network/`. The
second saves `results/my_network_2/`. If both exist, THAPPS tries
`my_network_3/` and continues until it can create a new directory.

| What you want | Argument to `model.run` |
| --- | --- |
| Derive the folder name from the INP | `results_dir="results"` |
| Give the run a name of your own | `output_dir="results/run_2"` |
| Stop if that exact name is taken | `output_dir="results/run_2", on_exists="error"` |
| Save the simulation without generating a dashboard | `results_dir="results", dashboard=False` |
| Keep the results in memory | Omit both directory arguments |

Choose one directory argument per call. THAPPS never replaces a saved run
in either mode. The directory reservation also works when jobs start together.
Leave `output_dir` out of `indicator_options`. THAPPS saves indicators inside
each run and rejects a separate destination to protect other runs.

**Match the timing between the two routes.** With the standard filenames,
`DURATION_S = 1800` and `TIME_STEP_S = 1` in the project runner correspond
to the timing in the Python example. The API uses 1,800 s if you omit the duration. Both routes default to five-second intervals,
plan coordinates in metres and the same original CTMI. The school example
explicitly sets one-second reports and 100 plan units per metre.

The saved-run API always records the inner wall and surface indicators.
`dashboard=False` skips the viewer and retains the calculation records.
Use [the optional Python arguments](docs/input_workbooks.md#python-project-settings)
to change the circulation rule, plan scale or CTMI independently.

### Where the dashboard title comes from

With direct Python calls, the first part of the title is the saved run name. The launcher, HTML and
indexed data share that name. With `results_dir`, THAPPS uses the INP
filename without its extension and adds a suffix such as `_2` for a repeated
run. With `output_dir`, it uses the last folder name. For a folder named
exactly `run`, it uses `metadata["case"]` when supplied, otherwise the INP stem.

The second part is the run's `label`. The default value `network` displays
the INP stem. Equal names appear once. For example, `output_dir="results/West"`
and `label="Weekday"` produce **West · Weekday** and `West.html`. Changing
either workbook filename leaves the title unchanged. See the
[input and export guide](docs/input_workbooks.md#open-an-offline-dashboard)
for manual exports.

For the saved example above, Windows users open `results/my_network/Open my_network dashboard.cmd`. On other platforms run `python results/my_network/dashboard/my_network.viewer.pyz`. The `run.storage_path` property locates the supporting data. Check `run.dashboard_error` if `run.dashboard_opener` is missing. The [Python API guide](docs/input_workbooks.md#python-api) covers source temperatures, snapshots, in-memory runs and reading saved time series.

## THAPPS modules

The [Python package](thapps) supplies the heat-transfer equations, numerical
methods and hydraulic coupling. Use [`config.py`](docs/input_workbooks.md#configure-your-project)
for project settings, including the circulation rule and CTMI temperatures.
The workbook supplies equipment targets and flow schedules.

| Module | Responsibility |
| --- | --- |
| `inputs` | Read and validate workbooks, initialise temperatures and classify functional paths |
| `properties` | Interpolate material and fluid properties and evaluate heat-transfer correlations |
| `hydraulics` | Advance the EPANET model and resolve flow-control settings |
| `temperature` | Identify straight and inclined pipe sections, transport water and calculate heat exchange |
| `tmv` | Resolve the mixer hierarchy, temperature targets and inlet demands |
| `coupled` | Load model files, coordinate the hydraulic and thermal calculations and mixer control, and run in memory or stream to disk |
| `heat_loss` | Summarise heat exchange from in-memory or streamed results |
| [`indicators`](thapps/indicators.py) | Define the TLRP response and calculate exposure, treatment potential and energy indicators |
| `results` | Log progress, record tables and diagnostics, build indexed map and plot data and read selected time series |
| `dashboard` | Generate, open and share dashboards, including local launchers and online views |

## Development and testing

From the repository root run `python -m unittest discover -s tests -t .`. The example and the tests use the same THAPPS package.

## Related publications

- [Tool to Model the Potential Risk of *Legionella* Growth in Premise Plumbing Systems](https://doi.org/10.3390/engproc2024069162) (Vargas et al., 2024) shows how different patterns of water use affect water age and temperature.
- [Modelling temperature in premise plumbing systems](https://doi.org/10.2166/hydro.2025.023) (Vargas et al., 2025) describes how the thermal model was calibrated and tested against measurements.

The indicator references are [Rosso et al. (1993)](https://doi.org/10.1006/jtbi.1993.1099)
for the CTMI model, [Ortiz et al. (2026)](https://doi.org/10.1016/j.watres.2026.126280)
for context on the example temperatures and [Cervero-Aragó et al. (2015)](https://doi.org/10.1371/journal.pone.0134726)
for the thermal response used in TLRP. See [how to read the indicators](#how-to-read-the-exposure-indicators).

## Citation and reuse

**Kevin Vargas** is the author of [THAPPS v1.0.0](https://github.com/varkas92/THAPPS/releases/tag/v1.0.0).
Use the [software citation](CITATION.cff) for this release. For reproducibility,
record the exact Git commit (`git rev-parse HEAD`) alongside the version.
See the [release notes](CHANGELOG.md) for an overview of the current version.

Both dashboards use the [S0 results from 28 December 2026](https://varkas92.github.io/THAPPS/school/S0.html#offline). Cite the data separately using the identifier `s0-r19b-20261228`.

The [BSD 3-Clause licence](LICENSE) covers the THAPPS software, including
the example scripts. See the [school data and map terms](examples/school/README.md#reusing-the-school-example)
for the example data, map content and third-party software.
