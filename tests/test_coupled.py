"""Real EPANET/thermal integration, including requested versus achieved flow."""

import unittest
from dataclasses import replace

import numpy as np
import pandas as pd
from wntr.network.controls import Control, ControlAction, SimTimeCondition

from tests.support.two_pipe_fixture import (
    build_network,
    material_properties,
    pipe_properties,
)
from tests.support.coupled_tmvs import circulation_case, hierarchical_case
from thapps.coupled import CouplingOptions, run_coupled
from thapps.hydraulics import HydraulicStepper
from thapps.inputs import NetworkInputs, sample_patterns
from thapps.temperature import ThermalOptions
from thapps.tmv import Piece, ordered_split, sample

NO_HEAT = ThermalOptions(radial=False, axial_conduction=False, axial_convection=False)
REGULATED_TMVS = CouplingOptions(zero_fcv_mode="closed", tmv_fcv_control="single_regulated")


class CoupledChecks(unittest.TestCase):
    def test_automatic_domains_without_a_mixer(self):
        inputs = NetworkInputs(
            pipe_properties(),
            pd.DataFrame({"D": [6 / 60000]}, index=[0]),
            pd.DataFrame(columns=["TMV", "target_T_C", "supplies", "mode"]),
            (),
        )
        options = dict(
            wall_cardinal_C=[15., 38.5, 45.],
            bulk_cardinal_C=[15., 38.5, 45.],
            inactivation=dict(temperature_C=[50., 60.], log10_per_s=[0.001, 0.01]),
        )
        def lengths():
            result = run_coupled(
                build_network(), inputs, material_properties(), duration_s=2,
                time_step_s=1, thermal_options=NO_HEAT, indicator_options=options, note=None,
            )
            return result.summary["indicators"]["length_by_domain_m"]

        self.assertEqual(lengths()["cold_water_distribution"], 5.0)
        self.assertNotIn("domains", options)
        options["domains"] = dict.fromkeys(inputs.pipes.index, "hot_water_distribution")
        self.assertEqual(lengths()["hot_water_distribution"], 5.0)

    def test_pump_restart_after_stationary_interval(self):
        network, inputs, properties = circulation_case()
        rate = 2.8 / 60000
        inputs.patterns = pd.DataFrame(
            {"S1": [0.0] * 6, "P_CIRC": [rate, 0.0, 0.0, rate, rate, rate]}, index=range(6)
        )
        states = []

        def observe(frame):
            states.append(frame.hydraulics.status_detail_source)
            return False

        run_coupled(
            network,
            inputs,
            properties,
            duration_s=5,
            time_step_s=1,
            coupling_options=replace(REGULATED_TMVS, stationary_zero_flow=True),
            note=None,
            stop_when=observe,
        )
        self.assertEqual(len(states), 6)
        self.assertEqual(
            [i for i, state in enumerate(states) if state == "static_zero_flow"], [1, 2]
        )

    @classmethod
    def setUpClass(cls):
        cls.hot = run_coupled(
            *hierarchical_case(),
            duration_s=10,
            time_step_s=5,
            thermal_options=NO_HEAT,
            coupling_options=REGULATED_TMVS,
            note=None,
        )
        cls.cold = run_coupled(
            *hierarchical_case(cold_design=True),
            duration_s=10,
            time_step_s=5,
            thermal_options=NO_HEAT,
            coupling_options=REGULATED_TMVS,
            note=None,
        )
        cls.startup = run_coupled(
            *hierarchical_case(stagnant=True),
            duration_s=20,
            time_step_s=5,
            coupling_options=replace(REGULATED_TMVS, tmv_temperature_mode="endpoint"),
            note=None,
        )
        cls.circ = run_coupled(
            *circulation_case(),
            duration_s=10,
            time_step_s=5,
            thermal_options=replace(ThermalOptions.standard(), axial_convection_mode="stagnant_only"),
            coupling_options=REGULATED_TMVS,
            note=None,
        )
        cls.combined = run_coupled(
            *circulation_case(fixture_Lmin=6),
            duration_s=10,
            time_step_s=5,
            coupling_options=REGULATED_TMVS,
            note=None,
        )

    def test_live_hierarchy_delivers_expected_temperatures_and_conserves_source_flow(
        self,
    ):
        r = self.hot
        self.assertEqual(r.summary["status"], "PASS_COUPLED")
        basin = r.tmvs.loc[(10, "TMV_B1")]
        local = r.tmvs.loc[(10, "TMV_LOCAL")]
        self.assertAlmostEqual(basin.node_mixed_T_C, 25, places=4)
        self.assertAlmostEqual(local.node_mixed_T_C, 38, places=4)
        self.assertAlmostEqual(
            local.requested_flow_m3_s, 6 / 60000 + basin.hot_setting_m3_s, places=12
        )
        np.testing.assert_allclose(r.results.link["flowrate"].SOURCE * 60000, 18, atol=1e-5)
        self.assertTrue(r.summary["live_temperature_tmv_controller"])

    def test_full_cold_design_keeps_shower_automatic_and_basin_cold(self):
        r = self.cold
        self.assertEqual(r.summary["status"], "PASS_COUPLED")
        self.assertEqual(r.tmvs.loc[(10, "TMV_B1"), "hot_setting_m3_s"], 0)
        self.assertAlmostEqual(r.tmvs.loc[(10, "TMV_B1"), "node_mixed_T_C"], 6, places=4)
        self.assertAlmostEqual(r.tmvs.loc[(10, "TMV_LOCAL"), "node_mixed_T_C"], 38, places=4)

    def test_ordered_control_samples_the_requested_volume_without_replacing_the_solver(self):
        run = run_coupled(
            *hierarchical_case(stagnant=True),
            duration_s=5,
            time_step_s=5,
            coupling_options=REGULATED_TMVS,
            note=None,
        )
        first = run.tmvs.loc[(0, "TMV_LOCAL")]
        self.assertEqual(run.summary["tmv_temperature_mode"], "ordered_volume")
        self.assertAlmostEqual(first.hot_endpoint_T_C, 20)
        self.assertGreater(first.hot_inlet_T_C, first.hot_endpoint_T_C)
        self.assertLessEqual(first.hot_inlet_T_C, 70)
        self.assertIsNotNone(run.summary["ordered_volume_diagnostics"])

    def test_startup_uses_initial_endpoint_temperatures_then_converges(self):
        r = self.startup
        self.assertEqual(r.summary["status"], "PASS_COUPLED")
        first = r.tmvs.loc[(0, "TMV_LOCAL")]
        self.assertEqual(first.hot_inlet_T_C, 20)
        self.assertEqual(first.cold_inlet_T_C, 20)
        self.assertEqual(first.hot_fraction, 1)
        self.assertGreater(r.tmvs.loc[(20, "TMV_LOCAL"), "hot_inlet_T_C"], 69)
        self.assertAlmostEqual(r.tmvs.loc[(20, "TMV_LOCAL"), "node_mixed_T_C"], 38, places=3)
        for frame in r.temperatures["links"]:
            self.assertTrue(all(6 - 1e-8 <= value <= 70 + 1e-8 for value in frame.values()))

    def test_circulation_only_splits_heater_and_cold_return_without_fresh_supply(self):
        r = self.circ
        self.assertEqual(r.summary["status"], "PASS_COUPLED")
        q = r.results.link["flowrate"].iloc[-1]
        self.assertLess(abs(q.SOURCE) * 60000, 0.001)
        self.assertLess(abs(q.FRESH_HEATER) * 60000, 0.001)
        self.assertLess(abs(q.FRESH_CENTRAL) * 60000, 0.001)
        self.assertGreater(q.RETURN_HEATER, 0)
        self.assertGreater(q.RETURN_CENTRAL, 0)
        self.assertAlmostEqual(
            (q.RETURN_HEATER + q.RETURN_CENTRAL) * 60000, q.P_CIRC * 60000, places=5
        )
        self.assertAlmostEqual(q.P_CIRC * 60000, 1, places=3)
        self.assertAlmostEqual(r.tmvs.loc[(10, "TMV_CENTRAL"), "node_mixed_T_C"], 65, places=3)
        self.assertGreater(r.temperatures["links"][-1]["RETURN"], 60)

    def test_combined_demand_and_circulation_count_child_hot_flow_plus_pump(self):
        r = self.combined
        self.assertEqual(r.summary["status"], "PASS_COUPLED")
        central, local = r.tmvs.loc[(10, "TMV_CENTRAL")], r.tmvs.loc[(10, "TMV_LOCAL")]
        self.assertAlmostEqual(
            central.requested_flow_m3_s, local.hot_setting_m3_s + 1 / 60000, places=12
        )
        self.assertAlmostEqual(r.results.link["flowrate"].iloc[-1].SOURCE * 60000, 6, places=4)
        self.assertAlmostEqual(
            r.pumps.loc[(10, "P_CIRC"), "achieved_flow_m3_s"] * 60000, 1, places=3
        )

    def test_reporting_retains_only_outer_grid_and_includes_native_fcv_status(self):
        r = self.startup
        self.assertEqual(list(r.results.node["demand"].index), [0, 5, 10, 15, 20])
        self.assertEqual(len(r.temperatures["links"]), 5)
        self.assertEqual(len(r.heat["PH"]["net_heat_change"]), 5)
        self.assertEqual(r.summary["internal_hydraulic_solves"], 5)
        self.assertEqual(r.summary["thermal_transport_steps"], 4)
        self.assertEqual(
            r.summary["numerical_options"]["transport"]["advection_method"],
            "sequential",
        )
        self.assertFalse(r.summary["internal_temperature_histories_saved"])
        self.assertTrue(set(r.tmvs.hot_status) <= {"ACTIVE", "OPEN", "CLOSED"})
        self.assertEqual(r.summary["native_status_source"], "EPANET full status report")
        self.assertIs(r.for_plotting()["results"], r.results)

    def test_ri_diagnostics_are_aggregated_and_do_not_enable_flowing_convection(self):
        d = self.circ.summary["richardson_diagnostic"]
        self.assertTrue(d["enabled"])
        self.assertEqual(
            self.circ.summary["axial_convection_rule"],
            "both_connected_elements_stagnant",
        )
        # At the heater tee the closed supply seat isolates only that inlet.
        statuses = self.circ.results.link["status"].iloc[:-1]
        self.assertTrue((statuses["FRESH_HEATER"] == "CLOSED").all())
        self.assertTrue((statuses["RETURN_HEATER"] == "OPEN").all())
        pairs = {frozenset((r["pipe_a"], r["pipe_b"])): r for r in d["interfaces"]}
        self.assertNotIn(frozenset(("FRESH_HEATER", "HWH_1")), pairs)
        active = pairs[frozenset(("RETURN_HEATER", "HWH_1"))]
        self.assertEqual(active["flow_state"], "flowing_flowing")
        self.assertEqual(active["evaluated_time_s"], 10.)
        self.assertGreater(active["flagged_time_s"], 0.)
        self.assertEqual(active["model_enabled_sampled_time_s"], 0.)

    def test_ri_flags_a_connected_stagnant_branch_beside_a_flowing_return(self):
        stagnant = replace(ThermalOptions.standard(), axial_convection_mode="stagnant_only")
        for thermal, expected in ((None, 10.), (stagnant, 0.)):
            with self.subTest(options=thermal):
                network, inputs, properties = circulation_case()
                inputs.pipes.loc["PH_LOCAL", "initial_T_C"] = 40.
                run = run_coupled(network, inputs, properties, duration_s=10, time_step_s=5,
                                  thermal_options=thermal, coupling_options=REGULATED_TMVS, note=None)
                interface = next(row for row in run.summary["richardson_diagnostic"]["interfaces"]
                                 if {row["pipe_a"], row["pipe_b"]} == {"PH_LOCAL", "RETURN"})
                self.assertEqual(interface["flow_state"], "flowing_stagnant")
                self.assertGreater(interface["flagged_time_s"], 0.)
                self.assertLessEqual(interface["evaluated_time_s"], 10 + 1e-9)
                self.assertEqual(interface["model_enabled_sampled_time_s"], expected)

    def test_standard_solver_respects_native_inputs_and_standalone_fcvs(self):
        wn, inputs, _ = circulation_case()
        self.assertFalse(CouplingOptions.for_network(wn, inputs).stationary_zero_flow)
        inputs.patterns.loc[5] = 0.
        self.assertTrue(CouplingOptions.for_network(wn, inputs).stationary_zero_flow)
        wn.add_valve("INDEPENDENT", "HL", "CL", valve_type="FCV", initial_setting=0.0001)
        standalone = CouplingOptions.for_network(wn, inputs)
        self.assertEqual(standalone.hydraulic_failure_recovery, "none")
        self.assertEqual(standalone.hydraulic_isolated_reference, "none")
        self.assertFalse(standalone.stationary_zero_flow)
        self.assertEqual(standalone.circulation_mode, "demand_compensated")
        wn.remove_link("INDEPENDENT")
        action = ControlAction(wn.get_link("RETURN"), "status", 0)
        wn.add_control("RULE", Control(SimTimeCondition(wn, "=", 5), action))
        native = CouplingOptions.for_network(wn, inputs)
        self.assertEqual(native.tmv_demand_substeps, 1)
        self.assertEqual(native.hydraulic_failure_recovery, "none")
        self.assertEqual(native.hydraulic_isolated_reference, "none")

    def test_standard_circulation_uses_current_pattern_and_live_hot_share(self):
        wn, inputs, props = circulation_case()
        # A fully hot local draw lets the test prescribe the exact load on the parent.
        patterns = pd.DataFrame(
            {"S1": [0, 2, 2, 3, 0, 0, 0, 5], "P_CIRC": [4, 4, 3, 3, 4, 0, 4, 4]},
            index=range(0, 16, 2),
        ) / 60000
        run = run_coupled(wn, replace(inputs, patterns=patterns), props, duration_s=15,
                          time_step_s=1, tmv_modes={"TMV_LOCAL": "full_hot"}, note=None)
        rows = run.pumps.xs("P_CIRC", level="name")
        self.assertEqual(run.summary["status"], "PASS_COUPLED")
        self.assertEqual(set(rows.control_mode), {"demand_compensated"})
        self.assertEqual(set(rows.owning_tmv), {"TMV_CENTRAL"})
        np.testing.assert_allclose(rows.baseline_flow_m3_s, patterns.P_CIRC.repeat(2))
        np.testing.assert_allclose(rows.downstream_demand_m3_s, patterns.S1.repeat(2))
        np.testing.assert_allclose(rows.requested_flow_m3_s * 60000,
                                   np.repeat([4, 2, 1, 0, 4, 0, 4, 0], 2), atol=1e-10)
        self.assertTrue((rows.loc[[6, 7, 10, 11, 14, 15], "achieved_flow_m3_s"] == 0).all())

    def test_circulation_modes_share_a_schedule_and_treat_cold_draws_correctly(self):
        # Times 0, 1, 2, 3 and 4 cover no draw, hot, cold-only, a stopped pump and restart.
        for mode, expected in (
            ("demand_compensated", [4, 2, 4, 0, 3]),
            ("additive", [4, 4, 4, 0, 3]),
            ("idle_only", [4, 0, 4, 0, 3]),
        ):
            with self.subTest(mode=mode):
                wn, inputs, props = circulation_case(cold_only_Lmin=0)
                inputs.patterns = pd.DataFrame({
                    "S1": [0, 2, 0, 0, 0], "T1": [0, 0, 2, 0, 0], "P_CIRC": [4, 4, 4, 0, 3],
                }) / 60000
                control = CouplingOptions.for_network(wn, inputs, circulation_mode=mode)
                run = run_coupled(wn, inputs, props, duration_s=4, time_step_s=1,
                                  tmv_modes={"TMV_LOCAL": "full_hot"}, coupling_options=control, note=None)
                self.assertEqual(run.summary["status"], "PASS_COUPLED")
                self.assertEqual(run.summary["circulation_control_mode"], mode)
                rows = run.pumps.xs("P_CIRC", level="name")
                np.testing.assert_allclose(rows.requested_flow_m3_s * 60000, expected, atol=1e-10)
                np.testing.assert_allclose(rows.baseline_flow_m3_s, inputs.patterns.P_CIRC)
                np.testing.assert_allclose(rows.downstream_demand_m3_s, inputs.patterns.S1)
                self.assertEqual(set(rows.control_mode), {mode})
                self.assertEqual(rows.achieved_flow_m3_s.loc[3], 0.)

                self.assertGreater(rows.achieved_flow_m3_s.loc[2], 0)
                if mode == "idle_only":
                    self.assertGreater(rows.total_fixture_request_m3_s.loc[2], 0)

    def test_local_cold_only_tap_leaves_the_pump_schedule_unchanged(self):
        for mode in ("demand_compensated", "idle_only", "additive"):
            with self.subTest(mode=mode):
                wn, inputs, props = circulation_case(fixture_Lmin=6, cold_only_Lmin=2)
                ctrl = CouplingOptions.for_network(wn, inputs, circulation_mode=mode)
                result = run_coupled(wn, inputs, props, duration_s=0, coupling_options=ctrl,
                                     tmv_modes={"TMV_LOCAL": "full_cold"}, note=None)
                pump = result.pumps.loc[(0, "P_CIRC")]
                self.assertEqual(result.summary["status"], "PASS_COUPLED")
                self.assertEqual(pump.downstream_demand_m3_s, 0)
                self.assertAlmostEqual(pump.requested_flow_m3_s * 60000, 1)
                self.assertGreater(pump.achieved_flow_m3_s, 0)

    def test_idle_only_stops_for_the_hot_share_of_a_mixed_draw(self):
        wn, inputs, props = circulation_case(fixture_Lmin=1)
        ctrl = CouplingOptions.for_network(wn, inputs, circulation_mode="idle_only")
        result = run_coupled(wn, inputs, props, duration_s=0, coupling_options=ctrl, note=None)
        pump = result.pumps.loc[(0, "P_CIRC")]
        local = result.tmvs.loc[(0, "TMV_LOCAL")]
        self.assertGreater(local.hot_setting_m3_s, 0)
        self.assertLess(local.hot_setting_m3_s, pump.baseline_flow_m3_s)
        self.assertAlmostEqual(pump.downstream_demand_m3_s, local.hot_setting_m3_s, places=12)
        self.assertEqual(pump.requested_flow_m3_s, 0)

    def test_standard_circulation_excludes_cold_share(self):
        run = run_coupled(*circulation_case(fixture_Lmin=1), duration_s=0, note=None)
        row = run.pumps.loc[(0, "P_CIRC")]
        local = run.tmvs.loc[(0, "TMV_LOCAL")]
        central = run.tmvs.loc[(0, "TMV_CENTRAL")]
        self.assertAlmostEqual(row.downstream_demand_m3_s, local.hot_setting_m3_s, places=12)
        self.assertNotAlmostEqual(row.downstream_demand_m3_s, central.hot_setting_m3_s, places=12)
        self.assertGreater(row.downstream_demand_m3_s, 0)
        self.assertLess(row.downstream_demand_m3_s * 60000, 1)
        self.assertAlmostEqual(60000 * (row.requested_flow_m3_s + row.downstream_demand_m3_s), 1)

    def test_zero_pump_request_closes_pump_and_partial_final_interval_is_exact(self):
        wn, inputs, props = circulation_case(fixture_Lmin=6)
        inputs.patterns.loc[:, "P_CIRC"] = 0
        r = run_coupled(
            wn,
            inputs,
            props,
            duration_s=8,
            time_step_s=7,
            thermal_options=NO_HEAT,
            note=None,
        )
        self.assertEqual(list(r.results.node["demand"].index), [0, 7, 8])
        self.assertTrue(all(r.pumps.status == "CLOSED"))
        self.assertTrue(all(r.pumps.achieved_flow_m3_s == 0))

    def test_finer_hydraulic_updates_do_not_create_extra_report_frames(self):
        r = run_coupled(
            *hierarchical_case(),
            duration_s=8,
            time_step_s=7,
            thermal_options=NO_HEAT,
            note=None,
            coupling_options=CouplingOptions(hydraulic_interval_s=1),
        )
        self.assertEqual(list(r.results.node["demand"].index), [0, 7, 8])
        self.assertEqual(r.summary["internal_hydraulic_solves"], 9)
        self.assertEqual(len(r.temperatures["links"]), 3)

    def test_transport_front_reaches_tap_at_total_pipe_volume_divided_by_flow(self):
        wn = build_network()
        inputs = NetworkInputs(
            pipe_properties(),
            pd.DataFrame({"D": [6 / 60000]}, index=[0]),
            pd.DataFrame(columns=["TMV", "target_T_C", "supplies", "mode"]),
            (),
        )
        r = run_coupled(
            wn,
            inputs,
            material_properties(),
            duration_s=25,
            time_step_s=1,
            thermal_options=NO_HEAT,
            note=None,
        )
        theoretical = sum(p.length * np.pi * p.diameter**2 / 4 for _, p in wn.pipes()) / 0.0001
        outlet = [frame["D"] for frame in r.temperatures["nodes"]]
        arrival = next(t for t, value in enumerate(outlet) if value < 20)
        self.assertGreaterEqual(arrival, theoretical)
        self.assertLess(arrival - theoretical, 1)
        self.assertAlmostEqual(outlet[-1], 6, places=8)

    def test_pressure_and_pump_failures_are_reported_without_relabelling_requests(self):
        # The standard single-regulated pair solves, but the pressure shortfall is recorded.
        standard = run_coupled(*hierarchical_case(), duration_s=0,
                               minimum_fixture_pressure_m={"B1": 100}, note=None)
        self.assertEqual(standard.summary["status"], "PASS_COUPLED")
        self.assertLess(standard.results.node["pressure"].loc[0, "B1"], 100)
        self.assertTrue(any("required fixture pressure" in issue
                            for issue in standard.summary["hydraulic_diagnostic_examples"][0]["issues"]))
        # Also retain the explicit dual-FCV example that issues an EPANET warning.
        r = run_coupled(*hierarchical_case(), duration_s=0, coupling_options=CouplingOptions(),
                        minimum_fixture_pressure_m={"B1": 100}, note=None)
        self.assertEqual(r.summary["status"], "HYDRAULIC_INFEASIBILITY")
        self.assertTrue(
            any(
                "required fixture pressure" in issue
                for issue in r.summary["failure_examples"][0]["issues"]
            )
        )
        wn, inputs, props = circulation_case()
        # The small pump cannot drive this extremely narrow, long return.
        wn.get_link("RETURN").diameter = 0.001
        wn.get_link("RETURN").length = 100
        r = run_coupled(wn, inputs, props, duration_s=0, note=None)
        self.assertEqual(r.summary["status"], "HYDRAULIC_INFEASIBILITY")
        row = r.pumps.loc[(0, "P_CIRC")]
        self.assertLess(row.achieved_flow_m3_s, row.requested_flow_m3_s)

    def test_private_source_contraction_keeps_original_model_ids_and_exact_boundary_head(
        self,
    ):
        wn, inputs, props = hierarchical_case()
        original = wn.get_link("SOURCE").length
        r = run_coupled(wn, inputs, props, duration_s=0, note=None)
        self.assertIn("J", r.network.junction_name_list)
        self.assertIn("SOURCE", r.network.pipe_name_list)
        self.assertEqual(r.results.node["head"].loc[0, "J"], 40)
        self.assertEqual(r.results.node["head"].loc[0, "R"], 40)
        self.assertEqual(r.results.link["velocity"].loc[0, "SOURCE"], 0)
        self.assertEqual(wn.get_link("SOURCE").length, original)
        self.assertFalse(hasattr(wn.get_link("PH"), "packages"))

    def test_similarity_scaling_preserves_darcy_weisbach_physical_results(self):
        wn = build_network()
        wn.get_link("P1").minor_loss = 3
        schedule = sample_patterns(pd.DataFrame({"D": [6 / 60000]}, index=[0]), 5, 0, note=None)
        states = []
        for scale in (1, 10):
            with HydraulicStepper(wn, schedule, numerical_length_scale=scale) as stepper:
                states.append(stepper.solve())
        for attribute in (
            "link_flow_m3_s",
            "link_velocity_m_s",
            "node_head_m",
            "node_pressure_m",
        ):
            a, b = getattr(states[0], attribute), getattr(states[1], attribute)
            np.testing.assert_allclose(list(a.values()), list(b.values()), rtol=1e-7, atol=1e-8)

    def test_conflicting_native_control_and_invalid_pressure_requirement_are_rejected(
        self,
    ):
        wn, inputs, props = hierarchical_case()
        action = ControlAction(wn.get_link("VH_TMV_LOCAL"), "status", 0)
        wn.add_control("CONFLICT", Control(SimTimeCondition(wn, "=", 5), action))
        with self.assertRaisesRegex(ValueError, "also targets a managed"):
            run_coupled(wn, inputs, props, duration_s=10, note=None)
        with self.assertRaises(ValueError):
            run_coupled(
                *hierarchical_case(),
                duration_s=0,
                minimum_fixture_pressure_m={"NOT_A_FIXTURE": 10},
                note=None,
            )


class OrderedProfileChecks(unittest.TestCase):
    """Exercise the profile guard and the fixed-interval energy balance."""

    def split(self, h, c, target=38.0):
        hot = [Piece(*x) for x in h]
        cold = [Piece(*x) for x in c]
        volume = sum(p.volume for p in hot)
        fraction, path = ordered_split(hot, cold, volume, target)
        self.assertTrue(0 <= fraction <= 1)
        a, b = fraction * volume, (1 - fraction) * volume
        th, wh, *_ = sample(hot, a)
        tc, wc, *_ = sample(cold, b)
        mean = (a * th * wh + b * tc * wc) / (a * wh + b * wc)
        return fraction, path, mean

    def test_shortcuts_and_equality(self):
        low = [(1, 38), (1, 22)]
        high = [(1, 41), (1, 46)]
        self.assertEqual(self.split(low, low)[:2], (1.0, "last_package_full_hot"))
        self.assertEqual(self.split(high, high)[:2], (0.0, "last_package_full_cold"))
        self.assertEqual(self.split([(2, 38)], [(2, 38)])[0], 1.0)
        self.assertEqual(self.split(low, high)[1], "ordered_list_walk")

    def test_hidden_hot_package(self):
        f, path, mean = self.split([(1, 35), (1, 60), (1, 35)], [(3, 20)])
        self.assertEqual(path, "heat_balance")
        self.assertAlmostEqual(mean, 38.0)
        self.assertAlmostEqual(f, (1 + 39 / 40) / 3)

    def test_hidden_cold_package_with_capacity_weighting(self):
        f, path, mean = self.split([(3, 60, 1.3)], [(2, 15, 0.8), (1, 45, 1.0)])
        self.assertEqual(path, "heat_balance")
        self.assertAlmostEqual(mean, 38.0)
        self.assertAlmostEqual(f, 23 * 0.8 / (22 * 1.3 + 23 * 0.8))

    def test_both_inlet_lists_are_checked(self):
        for hot, cold in (
            ([(2, 35)], [(1, 48), (1, 20)]),
            ([(1, 25), (1, 60)], [(2, 42)]),
        ):
            with self.subTest(hot=hot):
                _, path, mean = self.split(hot, cold)
                self.assertEqual(path, "heat_balance")
                self.assertAlmostEqual(mean, 38.0)

    def test_multiple_roots_favour_the_nominal_port(self):
        f, path, mean = self.split([(1, 60), (1, 5)], [(2, 30)])
        self.assertEqual(path, "heat_balance")
        self.assertAlmostEqual(f, (1 + 14 / 25) / 2)
        self.assertAlmostEqual(mean, 38.0)

    def test_unreachable_interior_optimum(self):
        f, path, mean = self.split([(1, 40), (1, 10)], [(2, 20)])
        self.assertEqual(path, "heat_balance")
        self.assertAlmostEqual(f, 0.5)
        self.assertAlmostEqual(mean, 30.0)

    def test_ordinary_walk_is_preserved(self):
        f, path, mean = self.split([(5, 64)], [(1, 43), (1, 26), (3, 14)])
        self.assertEqual(path, "ordered_list_walk")
        self.assertAlmostEqual(f, 0.316)
        self.assertAlmostEqual(mean, 38.0)

    def test_walk_residual_with_opposing_fronts(self):
        # The walk would stop with one parcel per side, averaging 32 °C.
        # Taking one full hot parcel and 12/19 of the next instead gives
        # (21 + 62 * 12/19 + 43 * 7/19) / 2 = 38 °C.
        for scale in (1, 1e-4, 2e-8):
            hot = [(scale, 21), (scale, 62)]
            cold = [(scale, 43), (scale, 15)]
            f, path, mean = self.split(hot, cold)
            self.assertEqual(path, "residual_balance")
            self.assertAlmostEqual(f, 31 / 38)
            self.assertAlmostEqual(mean, 38)

    def test_walk_residual_with_different_heat_capacities(self):
        hot = [(1, 21, 2), (1, 62, 2)]
        cold = [(1, 43, 1), (1, 15, 1)]
        f, path, mean = self.split(hot, cold)
        self.assertEqual(path, "residual_balance")
        self.assertAlmostEqual(f, (1 + 29 / 43) / 2)
        self.assertAlmostEqual(mean, 38)

    def test_walk_cannot_improve_best_available_prefix(self):
        # At the best split, the entire first hot parcel is used. Its
        # temperature is much too low to reach the target in this interval.
        hot = [(0.95, 30), (0.05, 50)]
        cold = [(1, 20)]
        f, path, mean = self.split(hot, cold)
        self.assertEqual(path, "ordered_list_walk")
        self.assertAlmostEqual(f, 1)
        self.assertAlmostEqual(mean, 31)

    def test_incomplete_profile_still_fails(self):
        with self.assertRaisesRegex(ValueError, "cover"):
            self.split([(1, 35)], [(0.5, 30)])


class DemandRefinementChecks(unittest.TestCase):
    """Keep the physical substeps separate from the native report clock."""

    options = replace(REGULATED_TMVS, tmv_demand_substeps=5)

    def test_pump_is_not_a_draw_and_stagnation_is_not_a_draw(self):
        wn, inputs, props = circulation_case()
        inputs.patterns = (
            pd.DataFrame({"S1": [0.0] * 5, "P_CIRC": [1, 0, 1, 1, 0]}, index=range(5)) / 60000
        )
        times = []
        run = run_coupled(
            wn,
            inputs,
            props,
            time_step_s=1,
            duration_s=4,
            note=None,
            coupling_options=replace(self.options, stationary_zero_flow=True),
            observe_step=lambda obs: times.append(obs.time_s),
        )
        self.assertEqual(times, [0, 1, 2, 3, 4])
        self.assertEqual(run.summary["tmv_demand_intervals_checked"], 0)
        self.assertEqual(run.summary["tmv_refined_intervals"], 0)

    def test_nested_mixer_front_preserves_reports_and_displaced_volume(self):
        times, reports, transported = [], [], []

        def observe(obs):
            self.assertEqual(obs.time_s, obs.hydraulics.time_s)
            times.append(obs.time_s)

        def record(histories, dt):
            self.assertTrue(histories["B1"])
            transported.append(dt)

        run = run_coupled(
            *hierarchical_case(stagnant=True),
            time_step_s=1,
            duration_s=2,
            note=None,
            coupling_options=self.options,
            thermal_options=NO_HEAT,
            observe_step=observe,
            observe_arrivals=record,
            stop_when=lambda obs: bool(reports.append(obs.time_s)),
        )
        np.testing.assert_allclose(times, [0, 0.2, 0.4, 0.6, 0.8, 1, 2])
        self.assertEqual(reports, [0, 1, 2])
        self.assertEqual(list(run.diagnostics.index), reports)
        self.assertEqual(run.summary["tmv_demand_intervals_checked"], 2)
        self.assertEqual(run.summary["tmv_refined_intervals"], 1)
        self.assertEqual(run.summary["tmv_extra_intervals"], 4)
        self.assertEqual(run.summary["ordered_volume_diagnostics"]["calls"], 12)
        self.assertEqual(
            run.summary["ordered_volume_diagnostics"]["refinement_triggers"]["TMV_LOCAL"]["span"], 1
        )
        np.testing.assert_allclose(transported, [0.2, 0.2, 0.2, 0.2, 0.2, 1])
        self.assertAlmostEqual(sum(transported), 2.0)

    def test_residual_refines_one_demand_interval_without_another_trigger(self):
        from unittest.mock import patch

        from thapps.tmv import CurrentPumpListWindow

        read = CurrentPumpListWindow.read
        temperatures = {"PH": (21, 62), "PC": (43, 15)}

        def fronts(window, pipe, node, volume):
            parts, info = read(window, pipe, node, volume)
            if pipe in temperatures:
                parts = [Piece(volume / 2, t, 1.0) for t in temperatures[pipe]]
            return parts, info

        # Force the two fronts in an otherwise normal hydraulic run.
        # A high span threshold isolates the residual trigger.
        with patch.object(CurrentPumpListWindow, "read", fronts):
            run = run_coupled(
                *hierarchical_case(), duration_s=1, time_step_s=1,
                coupling_options=replace(self.options, tmv_refinement_span_C=100),
                thermal_options=NO_HEAT, note=None,
            )
        stats = run.summary["ordered_volume_diagnostics"]
        self.assertEqual(run.summary["tmv_refined_intervals"], 1)
        self.assertEqual(run.summary["tmv_extra_intervals"], 4)
        self.assertEqual(stats["refinement_triggers"]["TMV_LOCAL"],
                         {"residual": 1, "guard": 0, "span": 0})
        self.assertEqual(stats["by_tmv"]["TMV_LOCAL"]["residual_balances"], 5)
        self.assertEqual(stats["residual_balance"], 5)

    def test_only_one_cold_fixture_is_sufficient(self):
        wn, inputs, props = hierarchical_case()
        inputs.patterns = (
            pd.DataFrame({"B1": [0] * 4, "S1": [0] * 4, "T1": [0, 6, 0, 6]}, index=range(4)) / 60000
        )
        run = run_coupled(
            wn,
            inputs,
            props,
            duration_s=3,
            time_step_s=1,
            note=None,
            coupling_options=self.options,
        )
        self.assertEqual(run.summary["tmv_demand_intervals_checked"], 1)
        self.assertEqual(run.summary["tmv_refined_intervals"], 0)

    def test_span_excludes_water_beyond_the_sampled_volume(self):
        from thapps.tmv import _selected_temperature_span

        profiles = {"H": [Piece(1, 50), Piece(1, 54), Piece(3, 90)], "C": [Piece(4, 20)]}
        self.assertEqual(_selected_temperature_span(profiles, 4, 0.5), 2)
        self.assertEqual(_selected_temperature_span(profiles, 4, 0.25), 0)
        self.assertEqual(_selected_temperature_span(profiles, 4, 0), 0)

    def test_guard_can_trigger_without_a_span_trigger(self):
        run = run_coupled(
            *hierarchical_case(),
            duration_s=5,
            time_step_s=5,
            coupling_options=replace(self.options, tmv_refinement_span_C=100.0),
            thermal_options=NO_HEAT,
            note=None,
        )
        self.assertEqual(run.summary["tmv_refined_intervals"], 1)
        triggers = run.summary["ordered_volume_diagnostics"]["refinement_triggers"]
        self.assertEqual(triggers["TMV_B1"]["guard"], 1)
        self.assertEqual(triggers["TMV_B1"]["span"], 0)

    def test_unambiguous_split_matches_one_step_and_native_stop(self):
        def simulate(options):
            return run_coupled(
                *hierarchical_case(),
                duration_s=4,
                time_step_s=1,
                coupling_options=options,
                thermal_options=NO_HEAT,
                note=None,
                stop_when=lambda obs: obs.time_s == 1,
            )

        a, b = simulate(REGULATED_TMVS), simulate(self.options)
        self.assertEqual(b.summary["duration_s"], 1)
        self.assertEqual(b.summary["tmv_refined_intervals"], 0)
        pd.testing.assert_frame_equal(a.tmvs, b.tmvs)
        self.assertEqual(a.temperatures, b.temperatures)

    def test_refinement_rejects_invalid_parameters(self):
        for n in (False, 0, -1, 2.5):
            with self.assertRaises(ValueError):
                replace(self.options, tmv_demand_substeps=n)
        for span in (False, 0, -1, np.nan, np.inf):
            with self.assertRaises(ValueError):
                replace(self.options, tmv_refinement_span_C=span)
