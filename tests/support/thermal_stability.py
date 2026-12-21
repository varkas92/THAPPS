"""Synthetic heat-exchange stability check, without a live TMV controller.

Run: python -m tests.support.thermal_stability
The closed-system examples prescribe flows without transporting water
parcels around circulation loops. They cannot establish design feasibility.
"""

import json

import numpy as np
import pandas as pd
import wntr

from tests.support.two_pipe_fixture import material_properties
from thapps.temperature import (
    SimulationContext,
    ThermalOptions,
    advance_heat_exchange,
    init_heat_tracking,
    initialise_temperature,
)


def make_context(nodes, pipes, *, options=None, properties=None, source=6):
    """Small hand-defined thermal mesh; dimensions/flows are SI, temperatures °C.

    Nodes map names to (x,y,z); pipes are dictionaries with name/start/end,
    length, diameter and initial. Optional fields set wall, heater and ambient.
    No EPANET hydraulic simulation is performed by this helper.
    """
    wn = wntr.network.WaterNetworkModel()
    wn.options.hydraulic = wntr.network.options.HydraulicOptions(headloss="D-W")
    for name, (x, y, z) in nodes.items():
        wn.add_junction(name, elevation=z, coordinates=(x, y))
    rows = []
    for pipe in pipes:
        name = pipe["name"]
        wn.add_pipe(
            name,
            pipe["start"],
            pipe["end"],
            length=pipe["length"],
            diameter=pipe["diameter"],
            roughness=1.5e-6,
        )
        rows.append(
            dict(
                ID=name,
                element_type=pipe.get("kind", "pipe"),
                room_T_C=pipe.get("ambient", 21),
                initial_T_C=pipe["initial"],
                pipe_material=pipe.get("material", "cu"),
                e_pipe_m=pipe.get("wall", 0.001),
                k_insulator_W_mK=0.036,
                e_insulator_m=pipe.get("insulation", 0.02),
                k_wall_W_mK=0,
                z_wall_m=0,
                heater_T_C=pipe.get("target", float("nan")),
                source_T_C=pipe.get("source", source),
            )
        )
    ctx = SimulationContext(
        wn=wn,
        pipes_df=pd.DataFrame(rows).set_index("ID", drop=False),
        duration=300,
        time_step=5,
        interpolators=properties or material_properties(),
        factor=1.1e-4,
        q_dics=init_heat_tracking(wn.link_name_list),
        source_temperature=source,
        thermal_options=options or ThermalOptions(),
    )
    initialise_temperature(ctx)
    return ctx


def pair_context(*, options=None, properties=None, length=0.1, diameter=0.01):
    return make_context(
        {"A": (0, 0, 0), "B": (length, 0, 0), "C": (2 * length, 0, 0)},
        [
            dict(
                name="P1",
                start="A",
                end="B",
                length=length,
                diameter=diameter,
                initial=70,
            ),
            dict(
                name="P2",
                start="B",
                end="C",
                length=length,
                diameter=diameter,
                initial=20,
            ),
        ],
        options=options,
        properties=properties,
    )


def constant_capacity(link):
    wall_area = np.pi * ((link.diameter + 2 * link.e_link) ** 2 - link.diameter**2) / 4
    return 1000 * 4180 * link.volume + 8900 * 385 * wall_area * link.length


def analytic_buoyancy_pair(tolerance=0.1, duration=600):
    options = ThermalOptions(
        radial=False, axial_conduction=False, max_temperature_change_K=tolerance
    )
    ctx = pair_context(options=options)
    link = ctx.wn.get_link("P1")
    capacity = constant_capacity(link)
    a = (
        ctx.factor
        * ctx.gravity
        * 0.0002
        / 1e-6
        * link.diameter**2
        * (np.pi * link.diameter**2 / 8)
        * 1000
        * 4180
    )
    expected_difference = 50 / (1 + 2 * a * 50 * duration / capacity)
    expected = np.array([45 + expected_difference / 2, 45 - expected_difference / 2])
    summary = advance_heat_exchange(ctx, {}, duration)
    actual = np.array([ctx.wn.get_link(name).temperature for name in ("P1", "P2")])
    return ctx, summary, expected, actual


def main():
    coarse = analytic_buoyancy_pair(0.1)
    fine = analytic_buoyancy_pair(0.05)
    fine_error = float(np.max(np.abs(fine[3] - fine[2])))
    coarse_error = float(np.max(np.abs(coarse[3] - coarse[2])))
    if not fine_error < coarse_error or fine_error > 0.03:
        raise RuntimeError("The axial-buoyancy solution failed analytic refinement.")
    ctx = make_context(
        {"A": (-0.1, 0, 0), "J": (0, 0, 0), "B": (0.1, 0, 0), "C": (0, 0.1, 0)},
        [
            dict(name="HOT", start="A", end="J", length=0.1, diameter=0.01, initial=75),
            dict(
                name="MID", start="J", end="B", length=0.1, diameter=0.015, initial=20
            ),
            dict(name="COLD", start="J", end="C", length=0.1, diameter=0.01, initial=6),
        ],
    )
    summary = advance_heat_exchange(ctx, {}, 300)
    final = {name: link.temperature for name, link in ctx.wn.pipes()}
    if not all(6 <= value <= 75 for value in final.values()):
        raise RuntimeError("The high-contrast tee exceeded its temperature bounds.")
    if summary.maximum_balance_residual_J > 1e-8:
        raise RuntimeError("The frozen-capacity heat balance failed.")
    print(
        json.dumps(
            dict(
                status="PASS_THERMAL_STABILITY",
                scope="Synthetic heat exchange, bounded updates and internal substeps only",
                hydraulic_run=False,
                live_temperature_tmv_controller=False,
                axial_natural_convection=True,
                merging=dict(
                    zero_flow="all parcels within each link",
                    flowing="max(T)-min(T) <= tolerance",
                    tolerance_C=0.1,
                ),
                tee=dict(
                    duration_s=300,
                    internal_substeps=summary.accepted_substeps,
                    minimum_substep_s=summary.minimum_substep_s,
                    final_temperature_C=final,
                    maximum_frozen_capacity_balance_residual_J=summary.maximum_balance_residual_J,
                ),
                analytic_buoyancy=dict(
                    duration_s=600,
                    final_temperature_C=fine[3].tolist(),
                    maximum_error_C=fine_error,
                    error_at_double_tolerance_C=coarse_error,
                    internal_substeps=fine[1].accepted_substeps,
                ),
                internal_temperature_histories_saved=False,
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
