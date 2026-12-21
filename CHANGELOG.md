# THAPPS release notes

## 1.0.0

THAPPS couples EPANET hydraulics to a thermal model of premise plumbing.
The school example shows how to test a design, assess it over five days
and examine the effect of individual changes.

### Running a model

- Install from the [repository root](README.md#get-started). The package and
  its examples share one installation. The [input guide](docs/input_workbooks.md)
  explains how to pair an INP network with the network and physical properties
  workbooks.
- THAPPS determines the hot and cold flows into each thermostatic mixing
  valve from the current inlet temperatures and the requested outlet
  temperature. A warning identifies valve endpoints drawn apart in plan or
  elevation. A valve has no thermal storage. Include a pipe if the distance
  represents real pipework.
- If EPANET reports warning 5 during inlet selection, THAPPS can retry a
  previously tried regulating inlet once at the same hydraulic time.
  Temporary trials with both inlets released are excluded from thermal
  transport. See [Reading mixer results](docs/input_workbooks.md#reading-mixer-results).
- The [school example](examples/school/README.md) separates design checks
  from operating demand patterns. Saved results include source and input
  hashes, solver diagnostics and time series. The [map guide](examples/school/maps/README.md)
  covers design maps, performance maps and individual offline dashboards.

### Reading thermal results

The following choices affect comparisons with earlier calculations.

- THAPPS adds the natural and forced water-side heat transfer coefficients.
  The forced term retains its limiting value at zero flow. The Reynolds
  number uses bulk-water viscosity and density. Between Reynolds numbers
  of 2,300 and 10,000 the model interpolates between the two endpoint
  Nusselt numbers. The [thermal correlations](examples/school/README.md#thermal-correlations)
  specify which lengths and temperatures enter each term.
- In the school example the pipe wall remains stationary as water parcels
  move. The wall stores heat and conducts it along the pipe. Reported
  radial heat exchange crosses the outer boundary. See the
  [energy balance](examples/school/assessment/README.md#radial-heat-exchange)
  for the difference between signed and gross exchange.
- The school configuration uses the wetted surface temperature for
  fixed-location exposure and treatment potential. Transported indicators
  use the water temperature. The [indicator definitions](examples/school/assessment/README.md#temperature-basis-for-the-indicators)
  explain the contact-area weighting and the separate bulk-water comparison.

### Comparing school designs

The five-day assessment starts on Thursday at 06:00 and includes the
weekend and Monday restart. It covers seven main configurations.
[Optional S7X](examples/school/assessment/README.md#optional-s7x-comparison)
retains the S6X pump schedule and restores the S3 temperature settings.
Its initial temperatures come from a scheduled weekday at those settings.

The design map compares coincident 3D sections across renamed and split
links. The performance maps and case dashboards share colour scales by
variable group. The school dashboards distinguish fresh water from flows
that include recirculation and report signed volumes at system boundaries.

The [S0 to S1 comparison](examples/school/analysis/README.md) estimates
the contributions of lower circulation flow, relocation with revised pipe
design, and thicker return insulation. Each of four matched runs covers a
school day followed by a day without draws. Calculate the shares using
the weighted estimates from those four runs. The consecutive five-day
assessment has a different demand history.

### Reproducing a study

Keep the code, input workbooks and output records from the same calculation.
The examples follow the current code. For a published study, use the
source and environment recorded with its archived results. The version
number alone cannot identify a particular calculation.
