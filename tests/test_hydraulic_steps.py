"""Real EPANET 2.2 integration checks for the stepping interface."""

import json
import tempfile
from unittest.mock import patch
import unittest
from copy import deepcopy
from pathlib import Path

import numpy as np
import pandas as pd
import wntr
from wntr.epanet.util import EN

from tests.support.two_pipe_fixture import build_network
from tests.support.hydraulic_steps import mixer_network, pump_network
from thapps.hydraulics import (
    HydraulicConvergenceError,
    HydraulicStepper,
    run_hydraulic_simulation,
    setup_network,
)
from thapps.inputs import sample_patterns


def schedule(values=(6, 3, 0, 6, 3), times=(0, 5, 10, 15, 20), step=5, duration=20):
    return sample_patterns(
        pd.DataFrame({"D": values}, index=times) / 60000, step, duration, note=None
    )


def collect(wn, requests):
    states, intervals = [], []
    with HydraulicStepper(wn, requests) as hydraulic:
        while True:
            states.append(hydraulic.solve())
            interval = hydraulic.advance()
            if interval == 0:
                break
            intervals.append(interval)
    return states, intervals


class HydraulicStepChecks(unittest.TestCase):
    def test_live_demands_follow_sampled_si_flows_with_base_one_lps(self):
        requests = schedule()
        with HydraulicStepper(build_network(), requests) as hydraulic:
            index = hydraulic._node_indices["D"]
            self.assertEqual(hydraulic._api.ENgetnodevalue(index, EN.BASEDEMAND), 1)
            for expected_time, expected_flow in requests.flows["D"].items():
                state = hydraulic.solve()
                self.assertEqual(state.time_s, expected_time)
                self.assertAlmostEqual(state.node_demand_m3_s["D"], expected_flow)
                self.assertAlmostEqual(state.link_flow_m3_s["P2"], expected_flow)
                self.assertFalse(state.warnings)
                hydraulic.advance()

    def test_seven_second_grid_keeps_previous_values_and_caps_final_step(self):
        requests = schedule(step=7)
        states, intervals = collect(build_network(), requests)
        self.assertEqual([s.time_s for s in states], [0, 7, 14, 20])
        self.assertEqual(intervals, [7, 7, 6])
        np.testing.assert_allclose(
            [s.node_demand_m3_s["D"] * 60000 for s in states], [6, 3, 0, 3]
        )

    def test_stepwise_matches_complete_epanet_demands_flows_and_pressures(self):
        requests = schedule()
        wn = build_network()
        states, _ = collect(wn, requests)
        baseline = HydraulicStepper(wn, requests).wn
        name = baseline.get_node("D").demand_timeseries_list[0].pattern_name
        baseline.get_pattern(name).multipliers = requests.flows["D"].to_numpy() / 0.001
        full = run_hydraulic_simulation(baseline)
        for state in states:
            t = state.time_s
            self.assertAlmostEqual(
                state.node_demand_m3_s["D"], full.node["demand"].loc[t, "D"], places=10
            )
            np.testing.assert_allclose(
                state.link_flow_m3_s["P2"],
                full.link["flowrate"].loc[t, "P2"],
                atol=1e-10,
            )
            np.testing.assert_allclose(
                state.node_pressure_m["D"], full.node["pressure"].loc[t, "D"], atol=1e-6
            )

    def test_manual_fcv_changes_include_zero_and_restore_regulation_after_open(self):
        wn = mixer_network()
        wn.get_link("VH_M").initial_status = "OPEN"
        requests = sample_patterns(
            pd.DataFrame({"B1": [6]}, index=[0]) / 60000, 5, 15, note=None
        )
        with HydraulicStepper(wn, requests) as hydraulic:
            for value in (3, 0, 6, 1):
                state = hydraulic.solve({"VH_M": value / 60000})
                self.assertAlmostEqual(state.fcv_setting_m3_s["VH_M"] * 60000, value)
                np.testing.assert_allclose(
                    state.link_flow_m3_s["VH_M"] * 60000, value, atol=0.0012
                )
                self.assertGreater(state.node_pressure_m["B1"], 0)
                hydraulic.advance()

    def test_pump_requests_control_on_off_and_are_not_speed_multipliers(self):
        requests = sample_patterns(
            pd.DataFrame({"P_CIRC": [0, 1, 2, 0]}, index=[0, 5, 10, 15]) / 60000,
            5,
            15,
            note=None,
        )
        states, _ = collect(pump_network(), requests)
        self.assertEqual(
            [s.link_open["P_CIRC"] for s in states], [False, True, True, False]
        )
        self.assertEqual(states[0].link_flow_m3_s["P_CIRC"], 0)
        self.assertEqual(states[-1].link_flow_m3_s["P_CIRC"], 0)
        np.testing.assert_allclose(
            states[1].link_flow_m3_s["P_CIRC"],
            states[2].link_flow_m3_s["P_CIRC"],
            atol=1e-9,
        )
        self.assertNotAlmostEqual(
            states[1].link_flow_m3_s["P_CIRC"],
            states[1].pump_requests_m3_s["P_CIRC"],
            places=6,
        )

    def test_scheduled_pump_preserves_speed_on_start_and_reopening(self):
        requests = sample_patterns(
            pd.DataFrame({"P_CIRC": [1., 0., 2.]}, index=[0, 1, 2]) / 60000,
            1, 2, note=None,
        )
        for speed in (0.75, 1., 1.2):
            with self.subTest(speed=speed):
                network = pump_network()
                network.options.hydraulic.inpfile_units = "LPS"
                network.options.hydraulic.accuracy = 1e-8
                network.options.time.duration = 0
                pump = network.get_link("P_CIRC")
                pump.base_speed = speed
                expected = run_hydraulic_simulation(network).link["flowrate"].loc[0, "P_CIRC"]
                pump.initial_status = "CLOSED"
                with HydraulicStepper(network, requests) as h:
                    for on in (True, False, True):
                        state = h.solve()
                        self.assertEqual(state.link_open["P_CIRC"], on)
                        self.assertAlmostEqual(
                            h._api.ENgetlinkvalue(h._link_indices["P_CIRC"], EN.SETTING),
                            speed if on else 0.,
                        )
                        self.assertAlmostEqual(
                            state.link_flow_m3_s["P_CIRC"], expected if on else 0., delta=2e-10
                        )
                        h.advance()
                self.assertEqual(pump.base_speed, speed)
                self.assertEqual(str(pump.initial_status).upper(), "CLOSED")

    def test_reservoir_pattern_clock_is_independent_of_workbook_schedule(self):
        network = build_network()
        network.add_pattern("source", [1., 1.25, .8])
        source = network.get_node("R")
        source.base_head = 40.
        source.head_pattern_name = "source"
        network.options.time.pattern_timestep = 5
        network.options.time.pattern_start = 2
        requests = schedule(values=(6, 3), times=(0, 4), step=4, duration=8)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.inp"
            wntr.network.write_inpfile(network, str(path), units="LPS")
            full = run_hydraulic_simulation(setup_network(path, 1, 8))
            np.testing.assert_allclose(full.node["head"]["R"], [40] * 3 + [50] * 5 + [32])
        with HydraulicStepper(network, requests, numerical_length_scale=2.) as h:
            for t, head, demand, interval in ((0, 40, 6, 3), (3, 50, 6, 1),
                                               (4, 50, 3, 4), (8, 32, 3, 0)):
                self.assertEqual(h.interval_limit(), interval)
                result = h.solve()
                self.assertEqual(result.time_s, t)
                self.assertAlmostEqual(result.node_head_m["R"], head)
                self.assertAlmostEqual(result.node_demand_m3_s["D"] * 60000, demand)
                self.assertEqual(h.advance(), interval)

    def test_unscheduled_pump_keeps_native_pattern_clock(self):
        network = pump_network()
        network.options.time.pattern_timestep = 5
        network.options.time.pattern_start = 2
        network.add_pattern("speed", [1., .8, .7])
        network.get_link("P_CIRC").speed_pattern_name = "speed"
        requests = sample_patterns(pd.DataFrame({"A": [0.]}, index=[0]), 4, 8, note=None)
        with HydraulicStepper(network, requests) as h:
            for t, speed in ((0, 1.), (3, .8), (4, .8), (8, .7)):
                self.assertEqual(h.solve().time_s, t)
                self.assertAlmostEqual(
                    h._api.ENgetlinkvalue(h._link_indices["P_CIRC"], EN.SETTING), speed
                )
                h.advance()

    def test_nonfinite_read_without_recovery_does_not_advance_or_replace_previous(self):
        with HydraulicStepper(build_network(), schedule()) as h:
            previous = h.solve()
            h.advance()
            native = h._api.ENgetlinkvalue

            def read(index, field):
                if field == EN.FLOW and index == h._link_indices["P1"]:
                    return float("nan")
                return native(index, field)

            with patch.object(h._api, "ENgetlinkvalue", side_effect=read):
                with self.assertRaisesRegex(HydraulicConvergenceError, "Non-finite") as cm:
                    h.solve()
            self.assertEqual(cm.exception.native_code, 0)
            self.assertEqual(
                cm.exception.diagnostics["nonfinite_fields"], {"link_flow_m3_s": ["P1"]}
            )
            json.dumps(cm.exception.diagnostics, allow_nan=False)
            self.assertIs(h._last_converged_state, previous)
            self.assertFalse(h.recovery_events)
            self.assertEqual(h.time_s, 5)
            with self.assertRaises(RuntimeError):
                h.advance()

    def test_nonfinite_output_uses_one_opt_in_retry_at_same_time(self):
        with HydraulicStepper(
            build_network(), schedule(), failure_recovery="cold_restart_once"
        ) as h:
            h.solve()
            h.advance()
            native = h._api.ENgetnodevalue

            def read(index, field):
                if field == EN.PRESSURE and index == h._node_indices["D"]:
                    return float("inf")
                return native(index, field)

            with patch.object(h._api, "ENgetnodevalue", side_effect=read):
                state = h.solve()
            self.assertEqual(state.time_s, 5)
            self.assertTrue(np.isfinite(state.node_pressure_m["D"]))
            self.assertAlmostEqual(state.link_flow_m3_s["P2"] * 60000, 3.)
            self.assertEqual(len(h.recovery_events), 1)
            failure = h.recovery_events[0]["original_failure"]["diagnostics"]
            self.assertEqual(failure["nonfinite_fields"], {"node_pressure_m": ["D"]})
            self.assertEqual(failure["native_code"], 0)
            self.assertEqual(h.advance(), 5)

    def test_persistent_nonfinite_output_does_not_trigger_more_recovery(self):
        with HydraulicStepper(
            build_network(), schedule(), failure_recovery="cold_restart_once"
        ) as h:
            cls = type(h._api)
            original = cls.ENgetlinkvalue

            def read(api, index, field):
                return float("nan") if field == EN.FLOW else original(api, index, field)

            with patch.object(cls, "ENgetlinkvalue", read):
                with self.assertRaises(HydraulicConvergenceError) as cm:
                    h.solve()
            self.assertEqual(len(h.recovery_events), 1)
            self.assertEqual(h.recovery_events[0]["outcome"], "FAILED")
            self.assertIsNone(h._last_converged_state)
            self.assertFalse(h._solved)
            self.assertEqual(h.time_s, 0)
            json.dumps(cm.exception.diagnostics, allow_nan=False)

    def test_infeasible_fcv_keeps_actual_flow_and_feasibility_warning(self):
        requests = sample_patterns(
            pd.DataFrame({"B1": [6]}, index=[0]) / 60000, 5, 0, note=None
        )
        with HydraulicStepper(mixer_network(hot_head=39), requests) as hydraulic:
            with self.assertLogs("wntr.epanet.toolkit", level="WARNING"):
                state = hydraulic.solve({"VH_M": 3 / 60000})
            self.assertTrue(state.warnings)
            self.assertAlmostEqual(state.fcv_setting_m3_s["VH_M"], 3 / 60000)
            self.assertLess(state.link_flow_m3_s["VH_M"], 3 / 60000)

    def test_native_control_events_do_not_skip_the_next_sample(self):
        wn = mixer_network()
        action = wntr.network.controls.ControlAction(
            wn.get_link("VH_M"), "setting", 2 / 60000
        )
        condition = wntr.network.controls.SimTimeCondition(wn, "=", 5)
        wn.add_control("native_event", wntr.network.controls.Control(condition, action))
        requests = sample_patterns(
            pd.DataFrame({"B1": [6]}, index=[0]) / 60000, 7, 20, note=None
        )
        states, intervals = collect(wn, requests)
        self.assertEqual([s.time_s for s in states], [0, 5, 7, 14, 20])
        self.assertEqual(intervals, [5, 2, 7, 6])
        self.assertAlmostEqual(states[1].fcv_setting_m3_s["VH_M"] * 60000, 2)

    def test_unit_normalisation_preserves_physical_lengths_roughness_and_pressure(self):
        for units in ("GPM", "LPM"):
            with self.subTest(units=units), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "network.inp"
                wntr.network.write_inpfile(build_network(), str(path), units=units)
                wn = wntr.network.WaterNetworkModel(str(path))
                with HydraulicStepper(wn, schedule(duration=0)) as hydraulic:
                    state = hydraulic.solve()
                    index = hydraulic._link_indices["P1"]
                    self.assertAlmostEqual(
                        hydraulic._api.ENgetlinkvalue(index, EN.ROUGHNESS),
                        0.0015,
                        places=6,
                    )
                    self.assertAlmostEqual(
                        hydraulic.wn.get_link("P1").length, 3, places=5
                    )
                    self.assertGreater(state.node_pressure_m["D"], 2.9)
                    self.assertLess(state.node_pressure_m["D"], 3)
                    np.testing.assert_allclose(
                        state.link_flow_m3_s["P2"], 0.0001, atol=1e-10
                    )

    def test_workbook_replaces_demands_only_on_copy_and_uses_dda(self):
        wn = build_network()
        wn.options.hydraulic.demand_model = "PDA"
        wn.options.hydraulic.demand_multiplier = 2
        wn.get_node("J").add_demand(0.002, None)
        wn.get_node("D").add_demand(0.003, None)
        original = deepcopy(wn.to_dict())
        with HydraulicStepper(wn, schedule(duration=0)) as hydraulic:
            state = hydraulic.solve()
            self.assertEqual(state.node_demand_m3_s["J"], 0)
            self.assertAlmostEqual(state.node_demand_m3_s["D"], 0.0001)
            self.assertEqual(hydraulic.wn.options.hydraulic.demand_model, "DDA")
        self.assertEqual(wn.to_dict(), original)

    def test_zero_duration_is_one_solve_and_context_closes_on_exception(self):
        hydraulic = HydraulicStepper(build_network(), schedule(duration=0))
        with hydraulic:
            self.assertEqual(hydraulic.solve().time_s, 0)
            self.assertEqual(hydraulic.advance(), 0)
            self.assertTrue(hydraulic.finished)
        self.assertIsNone(hydraulic._api)
        self.assertIsNone(hydraulic._temp)
        hydraulic = HydraulicStepper(build_network(), schedule())
        with self.assertRaisesRegex(RuntimeError, "deliberate"):
            with hydraulic:
                folder = Path(hydraulic._temp.name)
                raise RuntimeError("deliberate")
        self.assertFalse(folder.exists())
        self.assertIsNone(hydraulic._api)

    def test_invalid_formula_ids_settings_and_call_order_are_rejected(self):
        wn = wntr.network.WaterNetworkModel()
        with self.assertRaisesRegex(ValueError, "absolute roughness"):
            HydraulicStepper(wn, schedule())
        wrong = sample_patterns(
            pd.DataFrame({"missing": [0]}, index=[0]), 5, 0, note=None
        )
        with self.assertRaisesRegex(ValueError, "neither junctions nor pumps"):
            HydraulicStepper(build_network(), wrong)
        hydraulic = HydraulicStepper(build_network(), schedule())
        with self.assertRaisesRegex(RuntimeError, "with block"):
            hydraulic.solve()
        with hydraulic:
            with self.assertRaisesRegex(RuntimeError, "solve"):
                hydraulic.advance()
            for settings in ({"P1": 0}, {"missing": 0}):
                with self.assertRaises(ValueError):
                    hydraulic.solve(settings)
        requests = sample_patterns(
            pd.DataFrame({"B1": [6]}, index=[0]) / 60000, 5, 0, note=None
        )
        with HydraulicStepper(mixer_network(), requests) as hydraulic:
            for value in (-1, np.nan, None, True):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    hydraulic.solve({"VH_M": value})


if __name__ == "__main__":
    unittest.main()
