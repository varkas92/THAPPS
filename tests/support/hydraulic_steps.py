"""Synthetic EPANET stepping check, separate from school sizing and live TMVs.

Run from the repository root: python -m tests.support.hydraulic_steps
FCV settings below are assigned from time for this test, not from temperature.
"""

import json

import numpy as np
import pandas as pd
import wntr
from wntr.network.options import HydraulicOptions

from thapps.hydraulics import HydraulicStepper
from thapps.inputs import sample_patterns


def mixer_network(hot_head=50):
    """One manually regulated hot FCV and an open cold port anchor mixer pressure."""
    wn = wntr.network.WaterNetworkModel()
    wn.options.hydraulic = HydraulicOptions(headloss="D-W")
    wn.add_reservoir("HOT", base_head=hot_head)
    wn.add_reservoir("COLD", base_head=40)
    for name in ("H", "C", "M", "B1"):
        wn.add_junction(name)
    wn.add_pipe("PH", "HOT", "H", length=10, diameter=0.020, roughness=1.5e-6)
    wn.add_pipe("PC", "COLD", "C", length=10, diameter=0.020, roughness=1.5e-6)
    wn.add_valve("VH_M", "H", "M", diameter=0.020, valve_type="FCV", initial_setting=0)
    wn.add_valve(
        "VC_M",
        "C",
        "M",
        diameter=0.020,
        valve_type="FCV",
        initial_setting=0,
        initial_status="OPEN",
    )
    wn.add_pipe("PM", "M", "B1", length=0.2, diameter=0.015, roughness=1.5e-6)
    return wn


def regulated_mixer_network(hot_head=45, cold_head=40, hot_length=1, hot_diameter=.02):
    wn = wntr.network.WaterNetworkModel()
    wn.options.hydraulic = wntr.network.options.HydraulicOptions(headloss='D-W', accuracy=1e-8)
    for name, head in [('RH', hot_head), ('RC', cold_head)]:
        wn.add_reservoir(name, base_head=head)
    for name in ['H','C','M','D']:
        wn.add_junction(name, elevation=0)
    wn.add_pipe('PH','RH','H',length=hot_length,diameter=hot_diameter,roughness=1.5e-6)
    wn.add_pipe('PC','RC','C',length=1,diameter=.02,roughness=1.5e-6)
    for port in 'HC':
        wn.add_valve('V'+port+'_M',port,'M',diameter=.02,valve_type='FCV',minor_loss=10,initial_setting=0)
    wn.add_pipe('OUT','M','D',length=1,diameter=.02,roughness=1.5e-6)
    return wn


def pump_network():
    """A small loop whose return remains connected when its pump is closed."""
    wn = wntr.network.WaterNetworkModel()
    wn.options.hydraulic = HydraulicOptions(headloss="D-W")
    wn.add_reservoir("R", base_head=40)
    wn.add_junction("A")
    wn.add_junction("P_OUT")
    wn.add_pipe("FEED", "R", "A", length=1, diameter=0.020, roughness=1.5e-6)
    wn.add_curve("CURVE", "HEAD", [(0, 3), (0.0001, 2), (0.0003, 0.1)])
    wn.add_pump("P_CIRC", "A", "P_OUT", pump_type="HEAD", pump_parameter="CURVE")
    wn.add_pipe("RETURN", "P_OUT", "A", length=100, diameter=0.010, roughness=1.5e-6)
    return wn


def run_checks():
    raw = pd.DataFrame({"B1": [6, 6, 3, 0, 6]}, index=[0, 5, 10, 15, 20]) / 60000
    schedule = sample_patterns(raw, 5, 20, note=None)
    fractions = {0: 0, 5: 0.5, 10: 1, 15: 0, 20: 0.25}
    draws = []
    with HydraulicStepper(mixer_network(), schedule) as hydraulic:
        while True:
            request = float(schedule.flows.loc[hydraulic.time_s, "B1"])
            setting = request * fractions[hydraulic.time_s]
            state = hydraulic.solve({"VH_M": setting})
            np.testing.assert_allclose(
                state.node_demand_m3_s["B1"], request, atol=1e-12
            )
            np.testing.assert_allclose(state.link_flow_m3_s["VH_M"], setting, atol=2e-8)
            if state.warnings:
                raise RuntimeError(f"Unexpected hydraulic warning: {state.warnings}")
            draws.append(
                dict(
                    time_s=state.time_s,
                    demand_Lmin=state.node_demand_m3_s["B1"] * 60000,
                    hot_setting_Lmin=state.fcv_setting_m3_s["VH_M"] * 60000,
                    hot_flow_Lmin=state.link_flow_m3_s["VH_M"] * 60000,
                    cold_flow_Lmin=state.link_flow_m3_s["VC_M"] * 60000,
                    outlet_pressure_head_m=state.node_pressure_m["B1"],
                )
            )
            if hydraulic.advance() == 0:
                break

    requests = (
        pd.DataFrame({"P_CIRC": [0, 1, 2, 0, 1]}, index=[0, 5, 10, 15, 20]) / 60000
    )
    schedule = sample_patterns(requests, 5, 20, note=None)
    pumps = []
    with HydraulicStepper(pump_network(), schedule) as hydraulic:
        while True:
            state = hydraulic.solve()
            request = state.pump_requests_m3_s["P_CIRC"]
            if state.link_open["P_CIRC"] != (request > 0):
                raise RuntimeError("Unexpected pump on/off state.")
            if request == 0:
                np.testing.assert_allclose(
                    state.link_flow_m3_s["P_CIRC"], 0, atol=1e-12
                )
            if state.warnings:
                raise RuntimeError(f"Unexpected hydraulic warning: {state.warnings}")
            pumps.append(
                dict(
                    time_s=state.time_s,
                    requested_Lmin=request * 60000,
                    actual_Lmin=state.link_flow_m3_s["P_CIRC"] * 60000,
                    pump_open=state.link_open["P_CIRC"],
                )
            )
            if hydraulic.advance() == 0:
                break
    return dict(
        status="PASS_HYDRAULIC_STEPS",
        scope="Synthetic stepping, demand application and manual FCV changes only",
        thermal_run=False,
        live_temperature_tmv_controller=False,
        epanet_version="2.2",
        headloss="D-W",
        internal_flow_unit="m3/s",
        working_epanet_flow_unit="LPS",
        fixtures=draws,
        pump=pumps,
        pump_note="Positive requests switch the fixed-speed pump on; achieved flow is determined hydraulically. Flow regulation awaits the central-TMV controller.",
    )


def main():
    print(json.dumps(run_checks(), indent=2))


if __name__ == "__main__":
    main()
