# School network maps

[Explore the school comparison maps and S0 dashboard](../README.md#explore-the-results)
in your browser. The saved performance example includes an indicator plot
and CTMI sensitivity analysis in addition to the standard map builder output.

To build your own maps, run the commands below from the repository root.
The builder creates `examples/school/maps/results/` by default. Use
`--output-dir` to choose another destination. Rebuilding the school
comparison maps replaces the corresponding HTML files there and leaves
the simulation outputs unchanged. Each map embeds its data, styles and
Canvas renderer. Open the HTML file directly in a browser to use it offline.

Use **Projection** to switch between plan, elevation and 3D views.
Drag to pan in a plan view. In 3D, drag to rotate, hold Shift to pan
or use the camera controls. Scroll to zoom and hover over a pipe to see
its values. **Fit** keeps the viewing angle. **PNG** saves the current
view with its colour key.

## Network Design Maps

```console
python examples/school/maps/build.py --only design
```

Compare neighbouring configurations by route, internal diameter, insulation
thickness and functional classification. To include S6X → S7X, append
`--include-s7x` to the design command. No assessment results are needed.

The builder divides each straight pipe at the endpoints of overlapping
pipes in either configuration. It compares the resulting sections wherever
the centrelines coincide in three dimensions, even if the link IDs, endpoint
order or subdivisions differ. Pipes that meet at one point or overlap only
in projection have no shared length. The routing layer shows the portions
unique to each design. The other layers compare values on shared sections.
One section can contribute to more than one attribute total.

Hover over a section to see its length and the original link IDs, routes
and properties. The lengths in the summary refer to physical pipework.
The comparison leaves model links and simulation inputs unchanged.

To reproduce all seven comparisons and export their underlying sections, run

```console
python examples/school/maps/build.py --only design --include-s7x --design-csv
```

Each row of `Design_sections.csv` gives the two original link IDs where
available, the endpoints and length of the compared section, both sets of
properties and the changes. Sum `section_length_m` for a given comparison
and attribute. The change flags are 1 for changed and 0 for unchanged.
An empty flag means the section is present in only one configuration.

## Network Performance Maps

The dark navigation bar stays visible across **Max maps**, **Scenario
comparison** and **TMV profiles**. While you scroll through Max maps,
the scenario selector, filters and camera controls stay together below
the navigation bar. On small screens you can scroll the filters separately.

After the full assessment, supply the dated folder that contains
`batch_status.json`. Replace the sample path with your own.

```powershell
python examples/school/maps/build.py --batch "D:\SchoolResults\assessment\BATCH_FOLDER"
```

This builds both maps for S0 through S6X. Add `--include-s7x` to include
the corrected S7X from the same batch under `supplementary/S7X`.
Append `--only performance` to rebuild the performance map alone. The builder checks the completed cases, the time origin, the
input and script hashes, geometry, indicator coverage and one-second heat
records. It refuses short batches. Preserve the exact input files and code
used for the run. A resaved workbook may have a different checksum.

The performance map checks that the solver and school scripts match
the recorded hashes for every selected case. Use one complete batch for
each comparison. The single-case exporter below can also display an
individual modified case.

The performance page contains **Max maps**, a **Scenario comparison**
and **TMV inlet profiles**. Choose scenarios once to update all three.
All visible maps share a camera, a location filter and a scale for the
current variable. The comparison table shades the corresponding columns.
For individual elements and time histories, use the scenario dashboards
described below.

**S1 / S2 · Heat traps** shows the two technical rooms from the same
angle with the full TWPE layer. Each label identifies the cold-water
maximum in that room, even if a hot-water link has a higher value.
Select the maximum below the map to centre both views on that location.
This detail clips the geometry to the
displayed volume and uses a local origin in plan. Its X coordinate is 2 m
before the first heater centre and its Y coordinate is that of the second
heater. Values are still calculated for complete model links. Select
**Whole network** under **Region** to restore the original coordinates.
Ordinary region presets change the view without clipping the network.

For eight configurations, **S6X / S7X · Setpoints** compares the last
two cases. **S3 / S7X · Schedule** compares pump operation at the same
temperature setpoints. The navigation bar remains available in all sections.

The maps and the individual dashboards share colour stops. Thermal
exposure rises from near-black through purple and orange to yellow.
Heat exchange runs from dark red to amber, treatment potential from
deep green to lime and water age from navy to pale cyan. Temperature
retains a green midpoint between blue and red. Classification colours
identify categories. In the dashboard the signed radial rate uses a
neutral zero between blue for loss and red for gain.

The TWPE scale spans 0 to 120 equivalent hours, matching the five-day
dashboard. Percentages refer to the full assessment. The hot-water
screen is a filter on mean daily fixed-location TLRP. A TLRP colour
limit changes only the display and leaves the reported values unchanged.

Performance layers include bulk-water temperatures, water age, exposure and
treatment potential. TWPE and fixed-location TLRP use area-weighted rates
at the wetted inner surface. Fixed-location TLRP has its own map.
On either TWBE map, hover over a link to see the TLRP of the water
parcel at the selected TWBE peak. The details distinguish treatment
potential in distribution, outside distribution and along the full path.
The distribution- and source-referenced peaks can occur at different
times or belong to different parcels.
The ideal heaters retain their prescribed temperatures.
The screened hot-water TWPE maximum uses fixed-location treatment potential
strictly below 20 log over the five-day assessment, equivalent to a mean
below 4 log/day. This is a study screening criterion.

The six radial layers show heat gain, loss and gross exchange per metre.
The cumulative layers show totals in kWh/m and mark the end of the last
second contributing to each total. The peak layers show the largest
one-second mean rate in W/m and mark the end of the first second at
that peak. A zero has no event time. A missing result appears in grey.

Gross exchange adds [both directions of heat transfer](../assessment/README.md#radial-heat-exchange)
within each second. The builder checks the totals against the indicator
summary. When both the chunk index and indicator CSV record a change of
direction, the pipe, report time and amount must agree. If they differ,
check that the index, chunks and indicators came from the same run.

## Individual scenario dashboards

Use the THAPPS viewer to inspect a single case. By default, the builder
saves each dashboard and its matching time history in `results/dashboards/`.
The school comparison maps stay in the parent `results/` folder.

For the school batch, set `$batch` to the directory that contains
`batch_status.json` and the S0 through S6X folders. If S7X is present
under `supplementary/`, use the following command from the repository root.

```powershell
$batch = "D:\SchoolResults\assessment\BATCH_FOLDER"
python -u examples/school/maps/build.py --only dashboards --batch "$batch" --include-s7x
```

Omit `--include-s7x` to build just the seven main cases. For archived
results, append `--source-root "D:\SchoolResults\THAPPS"` with the
actual THAPPS folder used for the assessment. Its `thapps/` and
`examples/school/` folders must match the recorded checksums. The
exporter verifies the scenario IDs, workbooks, network, workflow and
solver before preparing the set. It leaves the original files in place.

| Generated file | What a reader can do |
| --- | --- |
| `Network_Design_Maps.html` | Compare consecutive designs, including S6X → S7X when selected |
| `Network_Performance_Maps.html` | Compare performance indicators, maps and inlet profiles offline |
| `dashboards/S3.html` | Inspect S3, including the whole-run maps, TWPE tools and opening reports |
| `dashboards/S3.thapps` | Choose **Open history** in S3 to reach every saved second of that case |

The same naming applies to S0, S1, S2, S4X, S5X, S6X and, if generated,
S7X. S7X uses the S3 network and setpoints, the S6X pump timetable
and its own [initial snapshot](../assessment/README.md#optional-s7x-comparison).

In **Heaters**, **System flows and volumes** shows the first heater inlet,
the fresh-water bypass before the return junction, their combined fresh
supply, the last heater outlet and the hot-water distribution inlet
downstream of the central TMV. The last two include any recirculation
through the respective boundary. Selecting individual heaters changes the
curves below the table. The table always covers the whole system. Export
the current window as CSV for the signed rates and volumes at each report.

For a five-day assessment there are 432,001 report times including both
Thursday 06:00 and Tuesday 06:00. A jump to a later window preserves the
accumulated heat totals from the start. A 300 s selection ending at the
last report may be shortened to fit. See the
[offline viewer guide](../../../docs/input_workbooks.md#open-an-offline-dashboard).
The school assessment saves fixed-location TWPE and TLRP, maximum mean
water age and peak TWBE with its paired treatment. These can be explored
in **Max**. The school run omits the individual pipe histories for these
indicators, so **All** only offers the available time-dependent variables.

The full export requires the original chunks. It reads them in blocks
and writes a separate history per case. Allow space for the new files.
Use a fresh `--output-dir` if the destination already contains a dashboards
folder. To test a shorter completed batch, use `--allow-short` with a
separate output directory. Short runs are labelled as tests.

## Reuse and adaptation

`layouts/<case>.json` stores the School drawing coordinates in metres, the
named routes, equipment and group labels. The display settings in
`templates/presentation.json` define the School views and map variables.
Both school templates use the same camera and drawing functions in
`templates/network_view.js` and the same styles in
`templates/network_style.css`. The builder embeds these resources in
each HTML file. They do not affect the workbooks or the simulation. When editing the School layout, update the affected coordinates,
endpoints, lengths and diameters together with the INP.

For an independent network with saved THAPPS indicators, use the generic
single-case exporter. It reads the network geometry directly from the INP.
This example uses the School coordinate scale of 100 map units per metre.
Change that value to reflect your own INP coordinates.

```powershell
python -m thapps.dashboard --case S1 "D:\SchoolResults\assessment\BATCH_FOLDER\S1\run" examples/school/inputs/s1/network.inp --output S1.html --map-units-per-metre 100 --start-weekday Thursday --start-seconds 21600 --radial
```

## Add time series to a single-case map

The single-case dashboard can include selected time series below the map.
Choose a completed assessment with indicators and the original result
tables. From the repository root, replace the sample batch folder in this
PowerShell command.

```powershell
$batch = "D:\SchoolResults\assessment\BATCH_FOLDER"
python -m thapps.dashboard --case S3 "$batch\S3\run" examples/school/inputs/s3/network.inp --output S3_series.html --node B2 --link TMV_B2-B2 --window 90 149 --start-weekday Thursday --start-seconds 21600
```

Open `S3_series.html` in a browser. The file contains the selected reports
and the plotting library. The companion `S3_series.audit.json` records
the checks and the included series. The scale comes from the saved run
unless you supply `--map-units-per-metre`.

* The location selector switches between the washbasin tap B2 and its
  final pipe. Use **Show on map** to find the selected location.
* The upper plot shows water temperature. The lower plot shows node
  demand or signed link flow in L/min. Its steps hold a reported value
  to the next report. Changes within a reporting interval are unresolved.
  B2 is idle in this window. To inspect delivered water, select a period
  with positive demand.
* Repeat `--node` or `--link` for additional IDs. The two `--window`
  limits are elapsed seconds, both inclusive. Only the chosen histories
  are embedded. Longer windows and more locations increase the HTML size.
  Omit these options for a map without time series. Add `--radial` for
  all six radial layers.
* Indicators on the map always cover the full run. The header identifies
  the unrestricted maximum and, when configured, the screened hot-water
  maximum separately. The map colours and rankings retain all links in
  the chosen location filter. The TLRP colour limit affects display only.

The single-case command works with other networks. Replace the INP path,
run folder, label, location IDs and optional clock origin. The multi-case
study maps use the school builder described above.

## Reading the TMV inlet profiles

The performance map traces the physical inlet routes from the network
links. The line plot follows the configurations selected on the map.
The bars show all cases, including S7X when present. Both position columns locate the centre
of the link with the highest TWPE, measured from the route start in
metres and as a percentage of the complete path.

The central TMV has three routes. Select the fresh supply, the return
through the pump to the cold inlet, or the return via heater 3 to the
hot inlet. Each group TMV has two routes. The cold route marks
take-offs to washbasin taps and toilets. The hot route starts at the
circulation take-off. The profiles use cumulative TWPE without the
headline screen. They describe fixed locations along each route.
The SVG and CSV controls export the displayed figure and its data.
