"""Build a two-pipe network for hydraulic and thermal tests.

Run `python -m tests.support.two_pipe_fixture` from the repository root.
Add `--dashboard` to inspect the results interactively. Material constants
and insulation dimensions apply only to this fixture.
"""

import argparse
import json
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import wntr

from thapps.hydraulics import run_hydraulic_simulation, setup_network
from thapps.temperature import (
    SimulationContext,
    get_network_data,
    get_temp_dics,
    init_heat_tracking,
)


def build_network(demand=0.0001):
    """A 3 m vertical inlet and a 2 m horizontal pipe; all inputs in SI."""
    wn = wntr.network.WaterNetworkModel()
    wn.options.hydraulic.headloss = "D-W"
    wn.add_reservoir("R", base_head=3, coordinates=(0, 0))
    wn.add_junction("J", elevation=0, coordinates=(0, 0))
    wn.add_junction("D", base_demand=demand, elevation=0, coordinates=(2, 0))
    wn.add_pipe("P1", "R", "J", length=3, diameter=0.020, roughness=1.5e-6)
    wn.add_pipe("P2", "J", "D", length=2, diameter=0.020, roughness=1.5e-6)
    return wn


def pipe_properties(initial=40, ambient=20, insulation_mm=6):
    """The same synthetic properties, expressed in the canonical SI table."""
    return pd.DataFrame(
        [
            dict(
                ID=name,
                room_T_C=ambient,
                initial_T_C=initial,
                pipe_material="cu",
                e_pipe_m=0.001,
                k_insulator_W_mK=0.036 if insulation_mm else 0,
                e_insulator_m=insulation_mm / 1000,
                k_wall_W_mK=0,
                z_wall_m=0,
                element_type="pipe",
            )
            for name in ("P1", "P2")
        ]
    ).set_index("ID", drop=False)


def material_properties():
    constants = dict(
        w_rho=1000,
        w_cp=4180,
        w_k=0.6,
        w_mu=0.001,
        w_beta=0.0002,
        cu_rho=8900,
        cu_cp=385,
        cu_k=390,
        a_rho=1.2,
        a_cp=1000,
        a_k=0.026,
        a_mu=0.000018,
    )
    return {
        name: (lambda temperature, value=value: value)
        for name, value in constants.items()
    }


def run_case(
    duration=30,
    time_step=5,
    demand=0.0001,
    initial=40,
    ambient=20,
    source=6,
    insulation_mm=6,
):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "dummy.inp"
        wntr.network.write_inpfile(build_network(demand), str(path), units="LPS")
        wn = setup_network(path, time_step, duration)
        results = run_hydraulic_simulation(wn)
    q_dics = init_heat_tracking(wn.link_name_list)
    context = SimulationContext(
        wn=wn,
        pipes_df=pipe_properties(initial, ambient, insulation_mm),
        duration=duration,
        time_step=time_step,
        interpolators=material_properties(),
        factor=1.1e-4,
        q_dics=q_dics,
        source_temperature=source,
    )
    thermal = get_temp_dics(results, context)
    return wn, results, thermal, q_dics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dashboard", action="store_true")
    args = parser.parse_args()
    wn, results, thermal, q_dics = run_case()
    temperatures = pd.DataFrame(thermal["temperatures"]["links"])
    if not np.isfinite(temperatures.to_numpy()).all():
        raise RuntimeError("Nonfinite temperatures in the dummy run.")
    print(
        json.dumps(
            dict(
                status="PASS",
                scope="Uncoupled two-pipe test",
                duration_s=30,
                time_step_s=5,
                report_frames=len(temperatures),
                demand_Lmin=float(results.node["demand"].loc[0, "D"] * 60000),
                final_bulk_temperature_C=thermal["temperatures"]["links"][-1],
            ),
            indent=2,
        )
    )
    if args.dashboard:
        from thapps.dashboard import create_dashboard_app, run_dashboard

        app = create_dashboard_app(
            data=get_network_data(wn),
            results_dic=[
                dict(
                    legend="Dummy",
                    results=results,
                    temperatures=thermal["temperatures"],
                )
            ],
            duration=30,
            time_step=5,
        )
        run_dashboard(app)


if __name__ == "__main__":
    main()
