"""Synthetic single-outlet fixture and arrival observer for controller tests."""

import math
import re
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

from thapps.inputs import NetworkInputs
from thapps.results import emit

KPA_PER_M = 9.80665
ROOT = Path(__file__).resolve().parents[1]


def _positive(value, name, *, allow_zero=False):
    if isinstance(value, (bool, np.bool_)) or not math.isfinite(value):
        raise ValueError(f"{name} must be finite and numeric.")
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f"{name} must be {'nonnegative' if allow_zero else 'positive'}.")


def isolate_outlet(inputs, network, fixture):
    """Return fresh input metadata with one constant draw and every pump off."""
    if not re.fullmatch(r"[BS]\d+", fixture):
        raise ValueError("Waiting tests select basin B<n> or shower S<n> nodes only.")
    if fixture not in inputs.patterns or fixture not in network.junction_name_list:
        raise ValueError(f"Unknown outlet: {fixture}.")
    parents = [name for name, row in inputs.valves.iterrows() if fixture in row.supplies]
    if len(parents) != 1:
        raise ValueError(f"{fixture}: expected one directly supplying TMV.")
    name = parents[0]
    target = float(inputs.valves.loc[name, "target_T_C"])
    if not np.isfinite(target):
        raise ValueError(f"{name}: an automatic target temperature is required.")
    flow = float(inputs.patterns[fixture].max())
    _positive(flow, "Outlet design flow")
    patterns = inputs.patterns.copy(deep=True)
    patterns.loc[:, :] = 0.0
    patterns.loc[:, fixture] = flow
    return replace(inputs, patterns=patterns), name, target, flow


class TapArrival:
    """Record the actual outlet node at every hydraulic epoch; no interpolation."""

    def __init__(
        self,
        fixture,
        target_C,
        *,
        tolerance_C=0.5,
        requirement_s=30,
        pressure_requirement_m=None,
        tmv=None,
        note=None,
    ):
        _positive(tolerance_C, "Temperature tolerance")
        _positive(requirement_s, "Waiting-time limit", allow_zero=True)
        if not math.isfinite(target_C):
            raise ValueError("Target temperature must be finite.")
        if pressure_requirement_m is not None:
            _positive(pressure_requirement_m, "Required pressure", allow_zero=True)
        self.fixture, self.target_C = fixture, float(target_C)
        self.tolerance_C, self.requirement_s = float(tolerance_C), float(requirement_s)
        self.pressure_requirement_m, self.tmv, self.note = (
            pressure_requirement_m,
            tmv,
            note,
        )
        self.trace = []
        self.hit = None
        self._next_progress = 0

    def __call__(self, observation):
        state, wn = observation.hydraulics, observation.network
        time = int(observation.time_s)
        temperature = float(wn.get_node(self.fixture).temperature)
        if not math.isfinite(temperature):
            raise ValueError(f"{self.fixture}: nonfinite outlet temperature.")
        requested = float(state.fixture_requests_m3_s[self.fixture])
        flow = float(state.node_demand_m3_s[self.fixture])
        pressure = float(state.node_pressure_m[self.fixture])
        pressure_ok = (
            None
            if self.pressure_requirement_m is None
            else pressure >= self.pressure_requirement_m - 1e-5
        )
        mixer = observation.mixers.get(self.tmv)
        row = dict(
            time_s=time,
            outlet_temperature_C=temperature,
            target_temperature_C=self.target_C,
            temperature_error_C=temperature - self.target_C,
            requested_flow_Lmin=requested * 60000,
            actual_node_demand_Lmin=flow * 60000,
            pressure_kPa=pressure * KPA_PER_M,
            required_pressure_kPa=(
                None
                if self.pressure_requirement_m is None
                else self.pressure_requirement_m * KPA_PER_M
            ),
            pressure_met=pressure_ok,
            hydraulic_snapshot_feasible=observation.feasible,
            maximum_pump_flow_Lmin=max(
                (abs(state.link_flow_m3_s[n]) * 60000 for n in state.pump_requests_m3_s),
                default=0.0,
            ),
            hot_inlet_temperature_C=(None if mixer is None else mixer.hot_inlet_T_C),
            cold_inlet_temperature_C=(None if mixer is None else mixer.cold_inlet_T_C),
            hot_FCV_status=(None if mixer is None else state.link_status[f"VH_{self.tmv}"]),
            cold_FCV_status=(None if mixer is None else state.link_status[f"VC_{self.tmv}"]),
        )
        reached = requested > 0 and abs(temperature - self.target_C) <= self.tolerance_C
        row["inside_temperature_band"] = reached
        self.trace.append(row)
        if reached and self.hit is None:
            self.hit = row.copy()
        if time >= self._next_progress or reached:
            emit(
                self.note,
                f"{self.fixture}: t={time} s; tap={temperature:.3f} C; pressure={row['pressure_kPa']:.2f} kPa; reached={reached}.",
            )
            self._next_progress = time + 60
        return reached

    def result(self):
        last = self.trace[-1]
        hit = self.hit
        pressure_assessed = self.pressure_requirement_m is not None
        feasible_hit = bool(
            hit is not None
            and hit["hydraulic_snapshot_feasible"]
            and hit["pressure_met"] is not False
        )
        within = None if hit is None else hit["time_s"] <= self.requirement_s
        return dict(
            fixture=self.fixture,
            target_temperature_C=self.target_C,
            tolerance_C=self.tolerance_C,
            stopping_rule="first sampled entry into the outlet-temperature band",
            target_reached=hit is not None,
            time_to_tap_s=None if hit is None else hit["time_s"],
            arrival_bracket_start_s=(
                None if hit is None else self.trace[-2]["time_s"] if len(self.trace) > 1 else 0
            ),
            simulated_duration_s=last["time_s"],
            waiting_limit_s=self.requirement_s,
            within_waiting_limit=within,
            feasible_at_arrival=None if hit is None else feasible_hit,
            waiting_limit_met_with_feasible_delivery=bool(
                within and feasible_hit and pressure_assessed
            ),
            fixture_pressure_assessed=pressure_assessed,
            outlet_temperature_final_C=last["outlet_temperature_C"],
            outlet_temperature_minimum_C=min(row["outlet_temperature_C"] for row in self.trace),
            outlet_temperature_maximum_C=max(row["outlet_temperature_C"] for row in self.trace),
            pressure_final_kPa=last["pressure_kPa"],
            required_pressure_kPa=last["required_pressure_kPa"],
            hot_inlet_final_C=last["hot_inlet_temperature_C"],
            cold_inlet_final_C=last["cold_inlet_temperature_C"],
            maximum_pump_flow_Lmin=max(row["maximum_pump_flow_Lmin"] for row in self.trace),
            status=(
                "TARGET_NOT_REACHED"
                if hit is None
                else (
                    "HYDRAULIC_INFEASIBILITY_AT_ARRIVAL"
                    if not feasible_hit
                    else (
                        "WAITING_LIMIT_MET"
                        if within and pressure_assessed
                        else (
                            "PRESSURE_NOT_ASSESSED"
                            if not pressure_assessed
                            else "WAITING_LIMIT_EXCEEDED"
                        )
                    )
                )
            ),
        )


def _dummy_case(fixture):
    """Three small pipes, two outlets, fixed material values; no school network."""
    import wntr

    wn = wntr.network.WaterNetworkModel()
    wn.options.hydraulic.headloss = "D-W"
    wn.add_reservoir("R", base_head=40)
    for name in ("J", "S1", "S2"):
        wn.add_junction(name, elevation=0)
    for name, start, end in (("P1", "R", "J"), ("P2", "J", "S1"), ("P3", "J", "S2")):
        wn.add_pipe(name, start, end, length=0.5, diameter=0.020, roughness=1.5e-6)
    pipes = pd.DataFrame(
        [
            dict(
                ID=name,
                room_T_C=21,
                initial_T_C=21,
                pipe_material="cu",
                e_pipe_m=0.001,
                k_insulator_W_mK=0,
                e_insulator_m=0,
                k_wall_W_mK=0,
                z_wall_m=0,
                element_type="pipe",
            )
            for name in ("P1", "P2", "P3")
        ]
    ).set_index("ID", drop=False)
    patterns = pd.DataFrame({"S1": [0.0], "S2": [0.0]}, index=[0])
    patterns.loc[:, fixture] = 6 / 60000
    inputs = NetworkInputs(
        pipes, patterns, pd.DataFrame(columns=["target_T_C", "supplies", "mode"]), ()
    )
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
    props = {name: (lambda temperature, value=value: value) for name, value in constants.items()}
    return wn, inputs, props
