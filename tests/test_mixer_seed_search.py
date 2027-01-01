"""Exercise the recovery policy on small synthetic networks."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from tests.support.coupled_tmvs import hierarchical_case
from tests.support.hydraulic_steps import regulated_mixer_network
from thapps.coupled import CouplingOptions, run_coupled
from thapps.hydraulics import HydraulicConvergenceError, HydraulicStepper
from thapps.inputs import sample_patterns


class MixerSeedSearch(TestCase):
    settings = {"VH_M": 3/60000, "VC_M": 3/60000}

    def fixture(self, head=35, *, parallel=False, budget=3):
        network = regulated_mixer_network(hot_head=head)
        for n in ("PC", "PH"):
            network.get_link(n).check_valve = True
        if parallel:
            network.add_pipe("PC2", "RC", "C", length=1, diameter=.02,
                             roughness=1.5e-6, check_valve=True)
        frame = pd.DataFrame({"D": [6., 6., 6.]}, index=[0, 1, 2]) / 60000
        step = self.enterContext(HydraulicStepper(
            network, sample_patterns(frame, 1, 2, note=None),
            zero_fcv_mode="closed", detailed_status=True,
            failure_recovery="cold_restart_once", max_restarts_per_step=budget,
        ))
        step.configure_single_regulated_tmvs({"M": ("D",)})
        step._tmv_fcv_control.cached["M"] = "VH_M" if head < 40 else "VC_M"
        return step

    @staticmethod
    def warning(state, fcv):
        return replace(state, native_warning_code=5, warnings=("FCV warning",),
                       native_warning_fcvs=(fcv,))

    def test_opposite_head_order_selects_opposite_inlet(self):
        for head, expected, blocked in [(35, "VH_M", "VC_M"), (45, "VC_M", "VH_M")]:
            with self.subTest(head=head):
                step = self.fixture(head)
                good = step.solve_checked(self.settings)
                step._tmv_open_ports = {"M": blocked}
                warned = self.warning(good, expected)
                with patch.object(step, "_solve_single_regulated", return_value=warned):
                    state = step.solve_checked(self.settings)
                self.assertFalse(state.warnings)
                self.assertEqual(state.tmv_fcv_control["open_ports"], {"M": expected})
                self.assertEqual(step._tmv_fcv_control.cached["M"], expected)
                self.assertTrue(all(state.node_demand_m3_s[n] == 0 for n in ("C", "H")))
                for k, q in self.settings.items():
                    self.assertAlmostEqual(state.link_flow_m3_s[k], q, delta=2e-8)
                self.assertEqual(step.time_s, 0)
                self.assertEqual(step.advance(), 1)

    def test_parallel_pipes_sharing_a_junction_have_one_draw(self):
        step = self.fixture(parallel=True)
        good = step.solve_checked(self.settings)
        routes = step._forward_seed_routes(self.settings, good.fixture_requests_m3_s, None, good)
        self.assertEqual(sorted(node for _, node in routes), ["C", "H"])

    def test_no_probe_closed_or_protected_pair_is_released(self):
        step = self.fixture()
        good = step.solve_checked(self.settings)
        for plan, settings in [
            ({}, self.settings),
            ({"M": ("VH_M", "VC_M")}, self.settings),
            ({"M": "VH_M"}, {**self.settings, "VC_M": 0.0}),
        ]:
            self.assertEqual(list(step._alternate_seed_plans(plan, settings, good, {})), [])

    def test_fail_physical_check_even_when_target_converges(self):
        step = self.fixture(budget=2)
        good = step.solve_checked(self.settings)
        warned = self.warning(good, "VC_M")
        before = step._api
        with patch.object(step, "_solve_single_regulated", return_value=warned):
            with self.assertRaises(HydraulicConvergenceError):
                step.solve_checked(self.settings, feasibility=lambda *_: (["low pressure"],0,0,0))
        self.assertEqual(step.recovery_events[0]["target_code"], 0)
        self.assertEqual(step.recovery_events[0]["target_issues"], ["low pressure"])
        self.assertEqual(step._restarts_at_time, 2)
        self.assertIs(step._api, before)
        self.assertIs(step._last_converged_state, good)
        with self.assertRaises(RuntimeError):
            step.advance()

    def test_inlet_retry_rejects_reverse_even_when_callback_is_permissive(self):
        step = self.fixture()
        good = step.solve_checked(self.settings)
        first = replace(self.warning(good, "VH_M"),
                        link_status={**good.link_status, "VH_M":"OPEN", "VC_M":"OPEN"})
        invalid = replace(good, link_flow_m3_s={**good.link_flow_m3_s, "VH_M": -1e-7})
        plan = {"M": "VC_M"}
        with patch.object(step, "solve", return_value=invalid):
            result, selected, event = step._retry_warning5_inlet(
                first, self.settings, {}, plan, {(("M","VH_M"),)}, lambda *_: ([],0,0,40))
        self.assertIs(result, first)
        self.assertEqual(selected, plan)
        self.assertFalse(event["recovered"])
        self.assertIn("reverse mixer flow", event["retry_issues"][0])

    def test_ordinary_native_success_never_enters_search(self):
        step = self.fixture()
        with patch.object(step, "_run_forward_seed", side_effect=AssertionError):
            result = step.solve_checked(self.settings, feasibility=lambda *_: (["diagnostic"],0,0,40))
        self.assertFalse(result.warnings)
        self.assertFalse(step.recovery_events)
        self.assertEqual(step.advance(), 1)

    def test_unresolved_warning_stops_before_thermal_transport(self):
        wn, inputs, props = hierarchical_case()
        options = CouplingOptions(
            tmv_temperature_mode="ordered_volume", tmv_fcv_control="single_regulated",
            hydraulic_failure_recovery="cold_restart_once", zero_fcv_mode="closed")
        original = HydraulicStepper._solve_single_regulated
        def unresolved(step, *args):
            state = original(step, *args)
            return self.warning(state, "VC_TMV_B1")
        with patch.object(HydraulicStepper, "_solve_single_regulated", unresolved), \
             patch.object(HydraulicStepper, "_forward_seed_routes", return_value=[]), \
             patch("thapps.coupled.prepare_packages") as prepare, \
             patch("thapps.coupled.advance_thermal_interval") as advance:
            with self.assertRaises(HydraulicConvergenceError) as caught:
                run_coupled(wn, inputs, props, duration_s=1, time_step_s=1, note=None,
                            coupling_options=options)
        self.assertEqual(caught.exception.time_s, 0)
        self.assertTrue(caught.exception.diagnostics["unresolved_mixer_recovery"])
        prepare.assert_not_called()
        advance.assert_not_called()
