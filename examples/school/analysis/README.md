# Contributions to the S0 to S1 energy savings

This optional comparison estimates how much each of three successive
design changes contributes to the difference between S0 and S1. It uses
the [assessment inputs](../inputs) and the same coupled solver as the
[school assessment](../assessment/README.md). The comparison can run
independently. It needs no previous results or map files.

## Four matched runs

| Run | Layout and initial temperatures | Design circulation request (L/min) | Return insulation (mm) |
| --- | --- | ---: | ---: |
| S0 | S0 | 4.33 | 20 |
| A_lower_flow | S0 | 2.80 | 20 |
| B_relocated | S1 | 2.80 | 20 |
| S1 | S1 | 2.80 | 40 |

Both `B_relocated` and `S1` use the revised S1 network, including the
58.5 m cold feed with a 16 mm internal diameter, the same initial
temperatures and the same circulation request. The only input difference
between them is the insulation on the 28 return links. The change from
`A_lower_flow` to `B_relocated` combines relocation and pipe design.
It cannot isolate relocation alone. S3's separate cold-water rerouting
lies outside this comparison.

For the Section 3.2 shares of external energy input and gross radial heat
exchange, generate all four estimates with the same source version and
the same set of workbooks. Do not combine results from different batches.

The table describes the supplied designs. The [script](run.py) reads
the full-precision circulation requests from the two assessment workbooks.
It follows the return from each take-off to the pump and along both paths
from the pump outlet to the central mixing junction and the heater return.
It changes the controls in memory and leaves the original files intact.

Each run starts from its parent layout's workbook temperatures. During the
first 24 hours the outlets follow the first school day, starting at 06:00.
The next 24 hours have no draws. Temperatures and energy histories carry
over at the boundary. The pump follows the usual demand compensation rule
throughout. The two intermediate runs estimate energy contributions only.
Their feasibility would require separate design checks.

## Run from the repository root

Check the input pairing and preview the four settings.

```console
python examples/school/analysis/run.py --validate
```

Check the four runs over five simulated seconds each.

```console
python examples/school/analysis/run.py --duration 5 --workers 2
```

Run the complete comparison with four workers. Choose `--workers 1` for
sequential execution. Each full run covers 172,800 seconds.

```console
python examples/school/analysis/run.py --workers 4
```

The runner prints a startup message before loading THAPPS. It then
checks the S0 and S1 workbooks for matching demand patterns and prints
the four case settings. With `--validate` the command ends here.

For a simulation, the runner then prints the dated results directory and
starts the workers. The [progress log](../README.md#reading-the-progress-log)
shows simulated time, percentage complete, water parcels, links and
parcels per link for each case. Workers report at the start, every 60
simulated seconds and at the end. The first estimate of time remaining
appears once simulated time advances.

Each invocation that starts simulations writes to a new dated directory
in `examples/school/analysis/results/`. Use `--output-dir` to change the parent
directory. An empty file named `STOP` in the dated directory requests a
cooperative stop. Short or interrupted runs produce no contribution estimates.

## Read the estimates

For each energy indicator, subtract cumulative readings at 0, 24 and 48 h
to obtain the school-day and no-draw-day energies. Estimate five-day energy
as three school days plus two no-draw days. This approximation gives the
same weight to each of the two no-draw days. The full assessment simulates
the entire weekend and the restart on Monday.

For each step, subtract the later estimate from the preceding estimate.
Divide this saving by the estimated S0 minus S1 saving for the same
indicator to obtain its share. A negative share indicates a step that
increased energy when the overall change was a saving. A zero total leaves
the percentage blank. The order matters. The relocation step includes the
revised routing and pipe design as well as the change of initial state
associated with the S1 layout.

| Output | Contents |
| --- | --- |
| `protocol.json` | Source file checksums, software versions, settings and return links |
| `batch_status.json` | Completion status and availability of contribution estimates |
| `case_energy.csv` | Daily and weighted five-day energies in kWh |
| `contributions.csv` | Stepwise savings and percentages for external energy input and gross radial heat exchange |
| `School_contributions_review.zip` | Compact copy of the tables, protocol, status and four indicator summaries |

Each run also retains the indicator histories, solver diagnostics and log.
Network chunks are omitted to save space. Use the regular assessment for
map generation. Keep the code version consistent across the four cases.
The relocation step includes the revised incoming service diameter and
all other differences between the two layouts. Its contribution cannot
isolate the effect of relocation alone. Repeat all four cases if the
code, geometry, controls or starting conditions change.

## Adapt the comparison

Edit the S0 and S1 assessment workbooks to change the endpoint settings.
This comparison assumes a constant design circulation request and uniform
return insulation within each endpoint. Both endpoints must have the same
school-day draws. For a different topology, review the take-off node IDs
and the two downstream endpoints in `return_pipes`. Confirm the selected
links in the generated protocol before interpreting the results.
