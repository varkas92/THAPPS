# School design basis

The [school guide](README.md) describes the seven supplied networks. This
page explains the choices specific to this example. Use [the workbook
guide](../../docs/input_workbooks.md) to prepare other networks. The
criteria below describe a modelling study. A design for an actual building
requires its own assessment of equipment, installation and operating conditions.

## Hydraulic inputs

The source head is 40.7886485 m, equivalent to 400 kPa at the reference
elevation using 9.80665 kPa/m. The boundary water temperature is 6 °C.
The INPs use L/s and Darcy–Weisbach. Ordinary copper and PEX roughnesses
are 0.0015 and 0.0005 mm, respectively. The school model uses the 20
points in the INP curve `NOVA_4132760` for the circulation pump. Use
the curve in the file to reproduce the calculation. The
[Wilo product listing][pump] identifies the pump family.

The supplied INPs use the zero multiplier `DRAW`. The base demands are
zero in S0 and 1 L/s in S1–S6X. During a coupled calculation, THAPPS
replaces these placeholders on a working copy with the workbook requests.
A standalone INP run will therefore give different loads. Keep all 44
outlet columns in `Patterns`, including the outlets that remain closed.

The feasibility draws each request 0.10 L/s **per fixture**, giving
4.40 L/s in total. A mixing valve divides the requested flow between
its ports. Apply the following residual pressure criteria at drawing points.

| Demand points | Minimum pressure | Basis for the study choice |
| --- | ---: | --- |
| B1–B12 | 170 kPa | [Oras Electra 6114Z, p. 6][oras] gives the pressure loss at 0.10 L/s. |
| S1–S26 | 100 kPa | [Rada S.PA 1, pp. 2–3][rada] gives the minimum maintained inlet pressure and the factory 6 L/min setting. |
| T1–T6 | 100 kPa | [EN 14124:2004, Table 1][wc] gives this as the lower end of the recommended dynamic range. |

The washbasin and cistern flows draw on NS 3055:1989, Table 1. See also
[Uponor's Norwegian handbook, p. 26][uponor-no]. For a washbasin tap the
study uses one controlled outlet request. The shower flow follows the
specific panel. [TEK17 § 15-5(2)][tek] gives the functional pressure
requirement. The numeric limits above are the study's equipment choices.

### Velocity limits

The school script applies the following limits in m/s by material and
resolved role. Check the resulting `resolved_links.csv` after changing a
network. [config.py](config.py) contains the complete mapping and overrides.

| Material | Roles | Limit (m/s) |
| --- | --- | ---: |
| Copper | `cold_main`, `mixer_feed`, `heater_feed` | 2.0 |
| Copper | `interstage`, `hot_supply`, `mixed_supply` | 1.5 |
| Copper | `cold_terminal` | 4.0 |
| Copper | `fixture_mix` | 2.5 |
| Copper | `return`, `heater_return` | 1.0 |
| PEX | `hot_supply`, `mixed_supply` | 4.0 |

These are project limits. For copper, consult SINTEF Byggforsk
[553.116][v1] and [753.141][v2] for the design and corrosion context.
The [Norwegian Uponor handbook][uponor-no] discusses 4 m/s for intermittent
Wirsbo-PEX service. Check applicability to the chosen material and duty
before reusing any limit. The hydraulic model checks the assigned limits
at the simulated flows.

## Pipe and insulation data

Use the [dimension tables](README.md#pipe-dimensions-and-insulation-requirements)
as the project's selection list. Copper follows the hard Cupori 110 Premium
R290 series in [SINTEF PS 0973][cu]. This certificate includes 64 × 2 mm
and 108 × 2.5 mm. The [Norwegian product sheet][cupori] has a different
108 mm option. PEX follows [SINTEF PS 0017][pex] and the 10 bar Aqua Pipe
table in [Uponor 1118689, p. 6][uponor]. For the unused 63 mm option the
table gives 8.6 mm wall thickness. Use the dimension table in preference
to the pressure-loss chart on p. 28.

The size references establish geometry. Material properties are separate
model inputs. For example, at 20 °C the school workbook uses PEX
conductivity 0.400 W/(m·K), density 926.3 kg/m³ and specific heat
2,300 J/(kg·K). [Uponor 1118689, p. 25][uponor-properties] lists a
conductivity of 0.35 W/(m·K) at 20 °C. For a product-specific simulation
review the complete property tables in [physical_properties.xlsx](inputs/physical_properties.xlsx).

| Insulation | Outside diameter of copper (mm) | Applied thickness (mm) | Fixed conductivity (W/(m·K)) |
| --- | --- | ---: | ---: |
| ArmaFlex XG | 15, 18, 22, 28, 35 | 6 | 0.03732 |
| ArmaFlex XG | 28, 42, 54, 64, 76.1 | 9 | 0.03732 |
| ROCKWOOL 800 | 18, 22, 35, 42, 54, 64 | 20 | 0.037 |
| ROCKWOOL 800 | 22 | 40 | 0.037 |
| Fitted stone wool | 18, 35, 54 | 20 | 0.037 |

The [ArmaFlex XG data sheet, pp. 2 and 4][foam] gives a formula for
6–19 mm tubes. Evaluated at a mean insulation temperature of 20 °C,
(35 + 0.1 × 20 + 0.0008 × 20²) / 1,000 gives 0.03732 W/(m·K).
The [ROCKWOOL 800 data][wool] give 0.037 W/(m·K) at 50 °C.
The model holds both conductivities constant. Fitted stone wool uses the
same value as the preformed sections. The [product schedule, pp. 2–4][sections]
identifies the standard sections, including NRF 9411514 for the 22 mm
return with 40 mm insulation.

Bare sections have zero insulation thickness. All PEX is bare in this
example. The insulation minima are choices for selected routes. The
[guidance to TEK17 § 14-3(2)][ins] addresses economic optimisation.
The product schedule alone cannot establish suitable thickness,
condensation protection or compliance for another installation.

## Reusing the design

When changing a pipe size, enter the **internal diameter** in the INP.
Update the pipe material, wall thickness and insulation in both workbooks.
For example, a pipe with an outside diameter of 76.1 mm and a wall
thickness of 2 mm has an internal diameter of 72.1 mm. Check the connected
ports, losses, route, heater volumes, initial conditions and map layout.
Updating the reference tables alone leaves the physical inputs unchanged.
The specification notes check the dimension pairs, product labels and
minimum insulation thicknesses. Check the conductivity values separately.

For a change limited to one operating schedule, edit only that workbook.
Run the [input checks](README.md#3-validate-and-test-the-installation),
inspect any specification notes and review the resolved link roles.
A changed operating condition may need its own design check. Use a fresh
batch and retain the matching source and input files.

[cu]: https://www.cupori.com/wp-content/uploads/2023/04/Sintef_Produktsertifikat_No_0973.pdf#page=1
[cupori]: https://cupori.com/wp-content/uploads/2022/05/Cupori_110_Premium_NO.pdf#page=1
[pex]: https://www.sintefcertification.no/product/download/495
[uponor]: https://www.uponor.com/getmedia/f58885a3-89c4-4694-9fae-cf6ff2ecc613/Uponor-TI-PEX-piping-systems-EN-1118689-v1-Jan-2021?disposition=attachment&sitename=UponorInternational#page=6
[uponor-properties]: https://www.uponor.com/getmedia/f58885a3-89c4-4694-9fae-cf6ff2ecc613/Uponor-TI-PEX-piping-systems-EN-1118689-v1-Jan-2021?disposition=attachment&sitename=UponorInternational#page=25
[uponor-no]: https://www.uponor.com/getmedia/be8e4610-4a80-4e54-9fd8-8415a101097a/bldtwtappevannshandbok-pex6012052009pdf?sitename=NorwayBLD#page=26
[foam]: https://www.armacell.com/sites/default/files/ArmaFlexXG-ProductBrochure-en-BH.pdf#page=2
[sections]: https://www.tekniskisolering.no/media/multicase/documents/dokumentasjon%20no_dk_se/rockwool%20hvac/r%C3%B8rsk%C3%A5l%20800%20med%20folie/produktblad%20-%20r%C3%B8rsk%C3%A5l%20800%20med%20tape.pdf#page=2
[wool]: https://www.rockwool.com/no/produkter/rockwool-800-rrskal-mtape/
[oras]: https://storage.googleapis.com/inriver-data/oras/master/ready/files/original/190871_943484-11-23.pdf#page=6
[rada]: https://www.radacontrols.com/media/u3wdmzmu/p6412_1-rada-shower-panel.pdf#page=2
[wc]: https://cdn.standards.iteh.ai/samples/6941/0f969e895c454e88a6669f5ace8e155f/SIST-EN-14124-2004.pdf#page=7
[pump]: https://wilo.com/no/no/Produkter-og-applikasjoner/no/produkter/star-z-nova_id146/4132760
[tek]: https://www.dibk.no/regelverk/byggteknisk-forskrift-tek17/15/ii/15-5
[ins]: https://www.dibk.no/regelverk/byggteknisk-forskrift-tek17/14/14-3
[v1]: https://www.byggforsk.no/dokument/547/dimensjonering_av_roer_for_tappevann_i_bygninger?version=4.1
[v2]: https://byggforsk.no/dokument/3159
