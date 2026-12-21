# THAPPS

The Thermo-Hydraulic Analyser for Premise Plumbing Systems (THAPPS) is a
Python package for simulating flow, water temperature, heat exchange and
water age in building water networks. It couples EPANET hydraulics with
thermal transport and uses simulated inlet temperatures to control
thermostatic mixing valves.

## Get started

Download or clone this repository. In a dedicated Python 3.11 or 3.12
environment, run the following commands from the repository root.

```console
python -m pip install -e .
python -c "import thapps; print(thapps.__version__)"
```

[Explore a worked example](examples/school/README.md) to try the interactive
guides, run a model and copy its input files as a starting point for your
own project.

## Build your own model

THAPPS uses three input files.

- An EPANET network file (`.inp`) defines the layout and hydraulic properties.
- A network workbook (`.xlsx`) defines the pipe properties, initial temperatures,
  demand patterns, pump requests and mixing valve settings.
- A physical properties workbook (`.xlsx`) supplies the properties of water,
  air and pipe materials.

The [input guide](docs/input_workbooks.md) describes the required fields,
units and [hydraulic settings](docs/input_workbooks.md#hydraulic-settings-and-diagnostics).
Follow [Run your own network](docs/input_workbooks.md#run-your-own-network)
to load the files, run a simulation and read the results. You can keep
short runs in memory or save reports to disk for later analysis.

## Development and testing

Run the [test suite](tests) from the repository root after installing THAPPS.

```console
python -m unittest discover -s tests -t .
```

<details>
<summary>Python modules and their responsibilities</summary>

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

</details>

## Citation and reuse

**Kevin Vargas** is the author of THAPPS. Cite the version you used.
See the [software citation](CITATION.cff) and [release notes](CHANGELOG.md).
The [BSD 3-Clause licence](LICENSE) covers THAPPS and the example scripts.
See each example for its data and map licences. Cite study datasets separately.
