# THAPPS | School S0

**THAPPS calculates the flows and temperatures. The dashboard lets you explore the saved results.** Run the example below to produce your own standard dashboard, or [open the published standard dashboard](https://varkas92.github.io/THAPPS/school/S0-standard.html) to see the expected output. The separate [guided tutorial](https://varkas92.github.io/THAPPS/school/S0-guided.html) teaches you how to use the dashboard with the same data.

<a id="run-s0-from-the-source-code"></a>

## Try the example

[Install THAPPS](../../README.md#get-started) and keep your Python environment active. Run these commands from the **repository root**, the folder containing `pyproject.toml`. Use the original files to reproduce the online standard dashboard. To model another building, go to [Run your own network](../../README.md#run-your-own-network).

**Check the supplied inputs.** The validation command makes no simulation or dashboard files.

```console
python examples/school/run.py --validate
```

Expect 920 links and 432,001 planned reports. The link count includes the 909 ordinary pipes and 11 heater elements. For a quick installation check, `python examples/school/run.py --duration 120` saves the first 121 reports in a separate run.

**Run the full example.** The default is **five days at one-second intervals**. Allow at least **50 GiB of free disk space** for this example and keep the computer awake. A full run can take many hours.

The reference S0 run used about 35.6 GiB for the compressed histories and dashboard together. The 50 GiB allowance includes room for supporting files and the free space that the example keeps in reserve. For a different network, duration or reporting interval, use the [disk space estimate](../../README.md#estimate-disk-space-before-a-long-run).

```console
python examples/school/run.py
```

[run.py](run.py) loads the three files in [inputs](inputs), applies the [S0 settings](config.py) and calls `model.run` once. THAPPS solves the hydraulics and heat transfer together, records the time histories and indicators, and builds one standard dashboard. A saved report captures the whole network at a single time. The clock starts at Day 1 06:00:00. With one report per second and the initial state at zero, the 432,000-second run saves 432,001 reports through Day 6 06:00:00.

### How the inputs and settings fit together

Read the files in this order to see how the school model is assembled. The first three provide the network and its properties. The last two specify and start the calculation.

| File | What it supplies |
| --- | --- |
| [network.inp](inputs/network.inp) | The network connections, hydraulic data and drawing coordinates |
| [network_properties.xlsx](inputs/network_properties.xlsx) | Starting temperatures, pipe and heater properties, valves and demand patterns |
| [physical_properties.xlsx](inputs/physical_properties.xlsx) | Temperature-dependent properties of the fluids and pipe materials |
| [config.py](config.py) | Filenames, output location, run settings, plan scale, circulation mode, CTMI temperatures and the seven links used by **Hot-water system flows and volumes** |
| [run.py](run.py) | The command that checks or simulates the model, saves the results and creates the dashboard |

In `config.py`, `PROJECT = None` picks up `school` from the folder containing `run.py`. `CASE = "S0"` supplies the case folder and filenames. `LABEL = "School example"` completes the dashboard title **S0 · School example**. The simulation starts at the displayed time of 06:00. The plan coordinates are in centimetres, so `PLAN_UNITS_PER_METRE = 100`. Review the [configuration guide](../../docs/input_workbooks.md#configure-your-project) before reusing these choices in a different model.

The **Pipes** sheet of `network_properties.xlsx` already contains the starting temperatures for Thursday at 06:00 in the **initial_T (°C)** column. For S0, these values came from the end of a simulated weekday. THAPPS starts the five days directly from the workbook. Water age, exposure and cumulative energy start at zero.

**Why can the pump stop when its entire column is positive?** S0 uses
[`CIRCULATION_MODE = "demand_compensated"`](../../README.md#choose-the-circulation-mode).
In **Patterns**,
`P_CIRC` is 4.333333333333 L/min on all 456 rows. The workbook lists changes
in scheduled flows. The simulation saves 432,001 reports, including the start.
In **Valves**, `TMV_CENTRAL` supplies six local mixers and `P_CIRC`. THAPPS
adds the hot-inlet requests from those six mixers. With no draw, the pump
request is about 4.33 L/min. Once their sum reaches the scheduled flow,
the pump request is zero. A toilet drawing directly from the cold supply
does not count towards that sum. Neither does the cold share drawn by the
local mixers. `VH_TMV_CENTRAL` is the central mixer's own hot inlet. Its
flow depends on the central mixer's total request, including circulation,
and its inlet temperatures. See [how to enter a changing schedule or a night shutdown](../../docs/input_workbooks.md#pump-commands-and-inp-patterns).

**Why is `SOURCE_TEMPERATURE_C` set to `None`?** The `SRC_CONNECTOR` row
in **Pipes** supplies 6 °C. THAPPS reads it automatically. See [source
temperatures in other projects](../../README.md#where-the-source-temperature-comes-from).

<a id="heater-measurements"></a>

**How does S0 measure flows through three heaters in series?** Compare
[section 5 of config.py](config.py) with [the labelled schematic](../../README.md#a-complete-example).
The table below maps the seven positions in that diagram to the real S0 links.

| Point | Field | S0 link ID | Why here? |
| --- | --- | --- | --- |
| A | `fresh` | `HWH_1__inlet` | Count new water once, at the first heater. |
| B | `outlet` | `HWH_3__outlet` | Measure the last outlet, including any water returned to heater 3. |
| C | `bypass` | `C0220-C_CENTRAL_JOIN` | Count the fresh bypass before it meets returning water. |
| D | `central_tmv_outlet` | `TMV_CENTRAL-H0001` | Measure the mixed supply leaving the central valve. |
| E | `circulation_return` | `P_CIRC_OUT-R0005` | Count the entire pump flow before it splits. |
| F | `return_to_heaters` | `HP_S0_25_000` | Measure the portion returning to heater 3. |
| G | `return_to_tmv` | `R0007-C_CENTRAL_JOIN` | Measure the portion joining the bypass before the central valve. |

In S0 the last heater supplies only the central TMV. Its hot inlet is
therefore B. Its cold inlet receives C + G. The dashboard can show the
two contributions without separate H or I entries. S0 also omits J,
the separate distribution reading in the generic example.

Use `python examples/school/run.py --validate` to see each link's INP
start and end nodes. A points into heater 1, B points out of heater 3
and F points back towards heater 3. Check the intended direction for
every link when adapting the example. Only **Hot-water system flows
and volumes** uses these measurements.

Keep the supplied values to reproduce S0. For another network, [enter your own starting temperatures](../../docs/input_workbooks.md#starting-temperatures). THAPPS requires no preliminary run.

**Which indicator settings reproduce S0?** Leave `CTMI_CARDINAL_C` at
`(9.7, 38.5, 48.3)` for both TWBE and TWPE. The standard TLRP curve is
already part of THAPPS. See [the source study and the parameter record](../../docs/input_workbooks.md#tlrp-source-and-saved-parameters).

### Open the local results

**On Windows, double-click `Open S0 dashboard.cmd`** in
`results/school/<timestamp>/S0/`. The simulation reaches 100% before the dashboard finishes indexing. Wait for **Open dashboard** and the path in the console. Use the maps, tables and plots to explore the run. Select **CSV**
on a plot to export a time series.

On other platforms, run `python S0.viewer.pyz` from `dashboard/` for the
five-day run. Keep the terminal open while viewing. A short run that fits
in a single block opens directly from `dashboard/S0.html`.

- **`dashboard/`** contains the portable viewer. For a full run keep
  `S0.html`, `S0.thplots`, `S0.viewer.pyz` and `Open S0.cmd` together.
  The launcher checks that the page and its data belong to this run.
- **`supporting_data/`** holds the files used for further analysis and
  rebuilding the dashboard. Follow `progress.log` there or watch the console
  for elapsed simulation time, percentage, parcels/links and estimated time remaining.

The local dashboard includes the general THAPPS **Guide**. For the four interactive school examples, use the [published tutorial](https://varkas92.github.io/THAPPS/school/S0-guided.html). The local run generates no tutorial or separate study analyses.

### Optional controls

- `--validate` checks the input files, basic settings, boundary link IDs and network classification without starting the solver.
- `--output-dir PATH` puts `<timestamp>/S0/` directly under `PATH` for this run.
- `--duration 360` produces a six-minute preview with the same four dashboard files as the full run.
- `--duration 120` runs just the first two minutes as an installation check. Its 121 reports fit inside a single HTML file. Use the plain command above for comparison with the published five days.

### Compare your results

Open your local dashboard and the [standard S0 dashboard](https://varkas92.github.io/THAPPS/school/S0-standard.html) side by side. Use the default five-day run for this comparison. Both dashboards should show **S0 · School example**.

| Where to look | Published S0 reading |
| --- | --- |
| Choose **Full run** in **Plots** and check the time range. | Day 1 06:00:00 to Day 6 06:00:00, with 432,001 reports |
| Set the map clock to Day 1 06:00:00. Expand **Hot-water system flows and volumes** and find **P_CIRC inlet** under **Circulation return**. | 60.26 °C |
| In the same table, read **Combined fresh water** in the **Whole run, L** column. | 6,380.40 L |
| Read **Circulation return** in that column. | 30,362.32 L |

These checks cover the start of the calculation, the reporting interval and two totals over the full five days. For a closer comparison, select the same pipe, variable and time range in both dashboards and export both plots as CSV. Numerical values can vary slightly with the platform and solver build. The online dashboards and the [offline download](#offline-use) read the original saved results.

### Use the same runner for another project

Follow [Run your own network](../../README.md#run-your-own-network) for the folder structure, a complete configuration and the commands for your first run. Copy the two scripts into a new folder, put your three model files in `inputs/` and edit your copy of `config.py`. Choose the [circulation rule](../../README.md#choose-the-circulation-mode) that matches your system and enter its schedule in **Patterns**. See the [settings reference](../../docs/input_workbooks.md#configure-your-project) for the other project values.

From your new project folder, run `python run.py --validate`, then `python run.py`. Leave `run.py` unchanged. Select your own measurement links for the [hot-water table](../../docs/input_workbooks.md#system-flows-and-volumes) or set `HEATER_BOUNDARIES = None`.

<a id="explore-the-results"></a>

## Open the five-day example

**[Open standard S0](https://varkas92.github.io/THAPPS/school/S0-standard.html)** · **[Open the guided tutorial](https://varkas92.github.io/THAPPS/school/S0-guided.html)** · [Read the interactive examples](https://varkas92.github.io/THAPPS/school/S0.html)

The standard dashboard includes the general THAPPS **Guide**. In the tutorial, choose **01a → Steps**. Try each task with the ordinary dashboard controls first. Use the shortcut to check your selection or return to the example after exploring on your own.

The online dashboards check the result index and preload about 6 MB of frequently used plots in the background. They read other selections on demand from the public GitHub files through a read-only service. You need an internet connection. You can also use the local launchers if you prefer to work offline or the service is unavailable.

## Four interactive examples

| Pair | First question | Follow-up |
| --- | --- | --- |
| 01 | How does the heater inlet warm up? | Where does wall exposure peak, and how does that compare with water age? |
| 02 | Which shower branches carry water? | How long does it take for the active showers to reach 35 °C? |
| 03 | How does demand affect recirculation? | What happens to total energy input over the same hour? |
| 04 | How does a mixer respond to changing inlet temperatures? | How much of each fixture’s demand comes from the group mixer? |

[Read the instructions online](https://varkas92.github.io/THAPPS/school/S0.html).
The guided shortcuts select the elements, variables and time ranges for each step.
The examples use the S0 reference run started on 28 December 2026. The pump plots and the energy table use the net hydraulic energy integrated by the solver.

## Optional local launchers

[Download both S0 dashboards](https://varkas92.github.io/THAPPS/school/THAPPS_S0.zip) and extract the ZIP into a new folder. Keep the original files and filenames together.
Use Python 3.11 or later. The local viewer needs only the Python standard library.
Leave the terminal open and press Enter there to finish.

| View | Windows | From a terminal in this folder |
| --- | --- | --- |
| Standard | Double-click `Open S0.cmd` | `python S0.viewer.pyz` |
| Guided | Double-click `Open S0 guided.cmd` | `python "S0 guided.viewer.pyz"` |

Both launchers open a local browser tab. They read verified blocks of results directly from the public GitHub release as needed. No local results or files are sent to GitHub.

## Offline use

To download all 15.09 GiB once for both views, run the following in this folder.
Keep at least 17 GiB free before starting.

```console
python S0.viewer.pyz --save
```

If interrupted, run it again. The launcher checks saved parts and skips complete
ones. If a network restricts downloads, place the original numbered files from
the [list of 32 S0 data files](https://varkas92.github.io/THAPPS/school/S0.html#parts)
in the same directory without joining them. With all parts present, launch
either dashboard as usual. Verify the saved set with `python S0.viewer.pyz --check`.
The same command without all the parts checks the online index and reads a verified sample from every part.

Keep the pages and launchers from this ZIP together. Opening the HTML file alone
shows how to start its launcher. If the data fail verification, restore the
named part from this release. Never rename results from a different run.

## Check the school heaters

Inspect **Heater details**. The pipe sections representing the body and connections together give the stored volume. See the [heater diagram](https://varkas92.github.io/THAPPS/school/mixers_and_heaters.html#heat). Expand **Hot-water system flows and volumes** to follow fresh supply, recirculation and the central mixer. The circulation return joins the third heater and the central mixer through separate paths.

## Trace a school mixer

In **Group 6**, showers S21–S26 draw mixed water directly. Washbasin taps B11 and B12 use their own mixers. B11 requests a variable share from the group mixer to reach 25 °C. In this workbook B12 is set to `full_cold`, so its entire draw comes from its cold inlet. WC cistern T6 draws cold water only. The guide compares demands with the flow and status of the corresponding valves. See the [Group 6 diagram](https://varkas92.github.io/THAPPS/school/mixers_and_heaters.html#school) or use the [offline guide](../../docs/interactive/README.md).

## Reusing the school example

- **Software.** The [BSD 3-Clause licence](../../LICENSE) covers THAPPS, including `run.py` and `config.py`. Third-party software retains its own terms.
- **School data.** The inputs, layout and original map content are available under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). When sharing or adapting this material, credit Kevin Vargas, NTNU, link to the licence and indicate any changes. [CC-BY-4.0.txt](CC-BY-4.0.txt) is an offline copy of the terms.

To run a project with your own data you need only THAPPS, the two scripts and your three inputs.
