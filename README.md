# THAPPS

The Thermo-Hydraulic Analyser for Premise Plumbing Systems simulates flow,
temperature, heat exchange and water age in building water networks. When
thermostatic mixing valves are present, THAPPS updates the inlet flow split
from the simulated temperatures and resolves the hydraulics.

## Get started

Install THAPPS once in a dedicated Python 3.11 or 3.12 environment.
Run the following commands from the repository root. The two validation
commands check the school inputs without starting simulations.

```console
python -m pip install -e .
python examples/school/feasibility/run.py --validate
python examples/school/assessment/run.py --validate
```

All examples use the shared [THAPPS package](thapps) and its
[dependencies](requirements.txt). After updating the repository, repeat
the installation command to pick up any dependency changes.

The [school example](examples/school/README.md) explains how to test the
installation, perform design checks and run the five-day assessment.
Examples follow the current THAPPS implementation, so results can change
between releases. For reproduction of the paper, use the corresponding
Zenodo archive with its code, inputs and environment instructions.

## Find your way around the school example

| Task | Where to start |
| --- | --- |
| Inspect the networks, initial temperatures and demand patterns | [Model inputs](examples/school/inputs) and [workbook format](docs/input_workbooks.md) |
| Review the study assumptions, operating limits and pipe classifications | [Design criteria](examples/school/config.py) and [automatic classification](docs/input_workbooks.md#functional-classification) |
| See how the example passes a case to THAPPS | [Shared school functions](examples/school/school_example_utilities/cases.py) |
| Check the circulation and design loads | [Feasibility checks](examples/school/feasibility/README.md) |
| Run the seven configurations with the operating schedules | [Five-day assessment](examples/school/assessment/README.md) |
| Generate the Network Design Maps and Network Performance Maps | [Map builder](examples/school/maps/README.md) |
| Explore a whole run offline | [Generic dashboard and time controls](docs/input_workbooks.md#open-an-offline-dashboard) or [one dashboard per school case](examples/school/maps/README.md#individual-scenario-dashboards) |
| Plot a selected node or pipe from saved reports | [Single-case HTML dashboard](examples/school/maps/README.md#add-time-series-to-a-single-case-map) and [live viewer](docs/input_workbooks.md#inspect-a-network-window) |
| Estimate the contributions to S0–S1 energy savings | [Supplementary analysis](examples/school/analysis/README.md) |

Each simulation uses one network file, one network-properties workbook and
the shared physical-properties workbook. Choose the network workbook for
the [intended workflow](examples/school/README.md#1-identify-the-model-files).
THAPPS derives functional roles from the network and workbook.
For the optional [S7X comparison](examples/school/assessment/README.md#optional-s7x-comparison),
the school script uses the S3 network and temperature setpoints, the S6X pump
schedule and a separate S7X snapshot for initial water and wall temperatures.
The JSON files under `maps/` control the school drawings and their display.
To start from your own network, see [Run your own network](docs/input_workbooks.md#run-your-own-network).

## Match the workbook to the network

Try the [interactive guides](docs/interactive/README.md). Open
[mixers and heaters](docs/interactive/mixers_and_heaters.html) in a browser
to follow the flow split and check a heater volume. If you are browsing
the source online, download the HTML file first.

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

## THAPPS modules

The [Python package](thapps) provides the reusable model. The school
example supplies the study settings and defines the sequence of runs.
For another network, start with the
[input guide](docs/input_workbooks.md#run-your-own-network).

| Module | Responsibility |
| --- | --- |
| `inputs` | Read and validate workbooks, initialise temperatures and classify functional paths |
| `properties` | Interpolate material and fluid properties and evaluate heat-transfer correlations |
| `hydraulics` | Advance the EPANET model and resolve flow-control settings |
| `temperature` | Identify straight and inclined pipe sections, transport water and calculate heat exchange |
| `tmv` | Resolve the mixer hierarchy, temperature targets and inlet demands |
| `coupled` | Load model files, coordinate the hydraulic and thermal calculations and mixer control, and run in memory or stream to disk |
| `heat_loss` | Summarise heat exchange from in-memory or streamed results |
| `indicators` | Calculate exposure, treatment and energy indicators when enabled |
| `results` | Write results and diagnostics, and read selected time series from workbooks or chunks |
| `dashboard` | Plot time series and generate interactive network maps |

## Development and testing

The two `--validate` commands above check the files for the selected
workflow. Use them when you edit a design. To compare the supplied school
example with the study assumptions or run the full developer suite, use
the first or second command below respectively.

```console
python -m unittest tests.test_school_reference
python -m unittest discover -s tests -t .
```

These [tests](tests) are optional. A deliberate change to a design can
fail a reference test while remaining a valid model. The launchers never
run the developer tests.

## Citation and reuse

**Kevin Vargas** is the author of THAPPS. Cite the version you used. The [software citation](CITATION.cff)
and [release notes](CHANGELOG.md) describe this version. When reusing
results from a study, cite the corresponding dataset separately.

The [BSD 3-Clause licence](LICENSE) covers the THAPPS software, including
the example scripts. See the [school data and map terms](examples/school/README.md#reusing-the-school-example)
for the example data, map content and third-party software.
