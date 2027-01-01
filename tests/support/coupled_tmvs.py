"""Small real EPANET/thermal checks for hierarchical TMVs and circulation.

Run: python -m tests.support.coupled_tmvs
The pump settings and geometry are synthetic test inputs.
"""

import argparse
import json

import numpy as np
import pandas as pd
import wntr

from tests.support.two_pipe_fixture import material_properties
from thapps.coupled import run_coupled
from thapps.inputs import NetworkInputs, _hierarchy_order
from thapps.temperature import ThermalOptions


class _Case:
    def __init__(self, stagnant=False):
        self.wn = wntr.network.WaterNetworkModel()
        self.wn.options.hydraulic = wntr.network.options.HydraulicOptions(
            headloss="D-W"
        )
        self.rows, self.valves = [], []
        self.stagnant = stagnant

    def node(self, name, x=0, y=0, z=0):
        self.wn.add_junction(name, elevation=z, coordinates=(x, y))

    def pipe(
        self,
        name,
        start,
        end,
        *,
        length=None,
        diameter=0.02,
        initial=20,
        ambient=21,
        material="cu",
        wall=0.001,
        kind="pipe",
        target=None,
        cv=False,
    ):
        if length is None:
            a, b = self.wn.get_node(start), self.wn.get_node(end)
            length = np.sqrt(
                (a.coordinates[0] - b.coordinates[0]) ** 2
                + (a.coordinates[1] - b.coordinates[1]) ** 2
                + (a.elevation - b.elevation) ** 2
            )
        self.wn.add_pipe(
            name,
            start,
            end,
            length=length,
            diameter=diameter,
            roughness=1.5e-6,
            check_valve=cv,
        )
        self.rows.append(
            dict(
                ID=name,
                room_T_C=ambient,
                initial_T_C=20 if self.stagnant and kind == "pipe" else initial,
                pipe_material=material,
                e_pipe_m=wall,
                k_insulator_W_mK=0.036,
                e_insulator_m=0.02,
                k_wall_W_mK=0,
                z_wall_m=0,
                element_type=kind,
                heater_T_C=target,
                source_T_C=6,
            )
        )

    def mixer(self, name, hot, cold, target, children):
        node = self.wn.get_node(hot)
        self.node(name, *node.coordinates, node.elevation)
        for port, start in (("H", hot), ("C", cold)):
            self.wn.add_valve(
                f"V{port}_{name}",
                start,
                name,
                diameter=0.02,
                valve_type="FCV",
                initial_setting=0,
                minor_loss=10,
            )
        self.valves.append(
            dict(
                TMV=name, target_T_C=target, supplies=tuple(children), mode="automatic"
            )
        )

    def source(self):
        self.wn.add_reservoir("R", base_head=40, coordinates=(-1, 0))
        self.node("J")
        self.pipe(
            "SOURCE", "R", "J", length=0.001, diameter=1, kind="boundary", initial=6
        )

    def finish(self, patterns):
        pipes = pd.DataFrame(self.rows).set_index("ID", drop=False)
        valves = pd.DataFrame(
            self.valves, columns=["TMV", "target_T_C", "supplies", "mode"]
        ).set_index("TMV", drop=False)
        patterns = pd.DataFrame(patterns).astype(float) / 60000
        inputs = NetworkInputs(
            pipes, patterns, valves, _hierarchy_order(valves, patterns)
        )
        properties = material_properties()
        properties.update(
            pex_rho=lambda t: 930, pex_cp=lambda t: 2300, pex_k=lambda t: 0.4
        )
        return self.wn, inputs, properties


def hierarchical_case(*, stagnant=False, cold_design=False):
    case = _Case(stagnant)
    case.source()
    for name, position in dict(
        HIN=(0.5, 0, 0),
        HOUT=(0.5, 0, 1),
        HL=(0.8, 0, 1),
        CL=(0.8, 0, 1),
        HB=(1.3, 0, 1),
        CB=(1.3, 0, 1),
        B1=(1.5, 0, 1),
        S1=(0.8, 0.3, 1),
        T1=(0, 0.3, 0),
    ).items():
        case.node(name, *position)
    case.pipe("HEATER_FEED", "J", "HIN", initial=6)
    case.pipe(
        "HWH_1",
        "HIN",
        "HOUT",
        initial=70,
        ambient=26,
        kind="heater",
        target=70,
        diameter=0.15,
        wall=0,
    )
    case.pipe("PH", "HOUT", "HL", initial=70)
    case.pipe("PC", "J", "CL", initial=6)
    case.mixer("TMV_LOCAL", "HL", "CL", 38, ("S1", "TMV_B1"))
    case.pipe("MIXED_BASIN", "TMV_LOCAL", "HB", initial=38)
    case.pipe("COLD_BASIN", "J", "CB", initial=6)
    case.mixer("TMV_B1", "HB", "CB", 25, ("B1",))
    if cold_design:
        case.valves[-1]["mode"] = "full_cold"
    case.pipe("OUT_B1", "TMV_B1", "B1", initial=6 if cold_design else 25)
    case.pipe(
        "OUT_S1",
        "TMV_LOCAL",
        "S1",
        initial=38,
        material="pex",
        wall=0.002,
        diameter=0.013,
    )
    case.pipe("TOILET", "J", "T1", initial=6)
    return case.finish({"B1": {0: 6}, "S1": {0: 6}, "T1": {0: 6}})


def circulation_case(*, fixture_Lmin=0, stagnant=False, cold_only_Lmin=None):
    case = _Case(stagnant)
    case.source()
    for name, position in dict(
        CJOIN=(0.2, 0, 0),
        HIN=(0.2, 0.3, 0),
        HOUT=(0.2, 0.3, 1),
        HC=(0.5, 0.15, 1),
        CC=(0.5, 0.15, 1),
        TEE=(0.65, 0.15, 1),
        HL=(0.95, 0.15, 1),
        CL=(0.95, 0.15, 1),
        S1=(0.95, 0.45, 1),
        RIN=(0.65, 0.65, 1),
        ROUT=(0.65, 0.65, 1),
        RETJOIN=(0.2, 0.65, 1),
    ).items():
        case.node(name, *position)
    case.pipe("FRESH_CENTRAL", "J", "CJOIN", initial=6, cv=True)
    case.pipe("FRESH_HEATER", "J", "HIN", initial=6, cv=True)
    case.pipe(
        "HWH_1",
        "HIN",
        "HOUT",
        initial=70,
        ambient=26,
        kind="heater",
        target=70,
        diameter=0.15,
        wall=0,
    )
    case.pipe("PH_CENTRAL", "HOUT", "HC", initial=70, ambient=26)
    case.pipe("PC_CENTRAL", "CJOIN", "CC", initial=60, ambient=26)
    case.mixer("TMV_CENTRAL", "HC", "CC", 65, ("TMV_LOCAL", "P_CIRC"))
    case.pipe("MAIN", "TMV_CENTRAL", "TEE", initial=65)
    case.pipe("PH_LOCAL", "TEE", "HL", initial=65)
    case.pipe("PC_LOCAL", "J", "CL", initial=6)
    case.mixer("TMV_LOCAL", "HL", "CL", 38, ("S1",))
    case.pipe(
        "OUT_S1",
        "TMV_LOCAL",
        "S1",
        initial=38,
        material="pex",
        wall=0.002,
        diameter=0.013,
    )
    case.pipe("RETURN", "TEE", "RIN", diameter=0.015, initial=60)
    case.wn.add_curve("SYNTHETIC", "HEAD", [(0, 3), (0.00005, 2), (0.00012, 0.2)])
    case.wn.add_pump(
        "P_CIRC", "RIN", "ROUT", pump_type="HEAD", pump_parameter="SYNTHETIC"
    )
    case.pipe("RETURN_TOP", "ROUT", "RETJOIN", diameter=0.015, initial=60)
    case.pipe("RETURN_CENTRAL", "RETJOIN", "CJOIN", diameter=0.015, initial=60, cv=True)
    case.pipe("RETURN_HEATER", "RETJOIN", "HIN", diameter=0.015, initial=60, cv=True)
    patterns = {"S1": {0: fixture_Lmin}, "P_CIRC": {0: 1}}
    if cold_only_Lmin is not None:
        case.node("T1", 0, 0.3, 0)
        case.pipe("COLD_ONLY", "J", "T1", initial=6)
        patterns["T1"] = {0: cold_only_Lmin}
    return case.finish(patterns)


def _brief(result):
    final = result.results.node["demand"].index[-1]
    flows = result.results.link["flowrate"].loc[final]
    rows = result.tmvs.xs(final).reset_index()
    return dict(
        status=result.summary["status"],
        duration_s=int(final),
        internal_hydraulic_solves=result.summary["internal_hydraulic_solves"],
        report_frames=result.summary["report_frames"],
        minimum_pressure_head_m=float(
            result.diagnostics.minimum_network_pressure_m.min()
        ),
        source_flow_Lmin=float(flows["SOURCE"] * 60000),
        final_tmvs=[
            dict(
                name=row["name"],
                hot_inlet_C=row["hot_inlet_T_C"],
                cold_inlet_C=row["cold_inlet_T_C"],
                mixed_node_C=row["node_mixed_T_C"],
                requested_Lmin=row["requested_flow_m3_s"] * 60000,
                hot_actual_Lmin=row["hot_actual_m3_s"] * 60000,
                cold_actual_Lmin=row["cold_actual_m3_s"] * 60000,
                hot_status=row["hot_status"],
                cold_status=row["cold_status"],
            )
            for row in rows.to_dict("records")
        ],
        pump_Lmin=float(flows["P_CIRC"] * 60000) if "P_CIRC" in flows else None,
        heater_return_Lmin=(
            float(flows["RETURN_HEATER"] * 60000) if "RETURN_HEATER" in flows else None
        ),
        central_cold_return_Lmin=(
            float(flows["RETURN_CENTRAL"] * 60000)
            if "RETURN_CENTRAL" in flows
            else None
        ),
        return_temperature_C=result.temperatures["links"][-1].get("RETURN"),
        heater_temperature_C=result.temperatures["links"][-1]["HWH_1"],
        flagged_flowing_stagnant_interfaces=[
            row
            for row in result.summary["richardson_diagnostic"]["interfaces"]
            if row["flow_state"] == "flowing_stagnant" and row["flagged_time_s"] > 0
        ],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--duration",
        type=int,
        help="Override every synthetic case duration, in seconds.",
    )
    args = parser.parse_args()
    if args.duration is not None and args.duration < 0:
        parser.error("--duration must be nonnegative.")
    duration_override = args.duration
    cases = {}
    no_exchange = ThermalOptions(
        radial=False, axial_conduction=False, axial_convection=False
    )
    for name, args, options, duration in (
        ("hierarchy_hot", hierarchical_case(), no_exchange, 20),
        ("hierarchy_cold", hierarchical_case(cold_design=True), no_exchange, 20),
        (
            "post_stagnation",
            hierarchical_case(stagnant=True),
            ThermalOptions(integration_method="implicit", merge_adjacent_packages=True),
            20,
        ),
        (
            "circulation_only",
            circulation_case(),
            ThermalOptions(integration_method="implicit", merge_adjacent_packages=True),
            30,
        ),
        (
            "demand_and_circulation",
            circulation_case(fixture_Lmin=6),
            ThermalOptions(integration_method="implicit", merge_adjacent_packages=True),
            30,
        ),
    ):
        result = run_coupled(
            *args,
            duration_s=duration if duration_override is None else duration_override,
            time_step_s=5,
            thermal_options=options,
            note=None,
        )
        if result.summary["status"] != "PASS_COUPLED":
            raise RuntimeError(f"{name}: {result.summary['failure_examples']}")
        cases[name] = _brief(result)
    print(
        json.dumps(
            dict(
                status="PASS_COUPLED_TMVS",
                live_temperature_tmv_controller=True,
                scope="Synthetic hydraulic, thermal, hierarchy and circulation checks",
                internal_temperature_histories_saved=False,
                cases=cases,
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
