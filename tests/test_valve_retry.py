"""Failure and control-flow coverage for same-time EPANET warning 5 recovery."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from tests.support.hydraulic_steps import regulated_mixer_network
from thapps.hydraulics import HydraulicConvergenceError, HydraulicStepper
from thapps.inputs import sample_patterns


class InletRecovery(TestCase):
    settings = {"VH_M": 3 / 60000, "VC_M": 3 / 60000}

    def setUp(self):
        requests = pd.DataFrame({"D": [6, 6, 6]}, index=[0, 1, 2]) / 60000
        schedule = sample_patterns(requests, 1, 2, note=None)
        self.step = self.enterContext(HydraulicStepper(
            regulated_mixer_network(hot_head=35), schedule,
            zero_fcv_mode="closed", detailed_status=True,
        ))
        self.step.configure_single_regulated_tmvs({"M": ("D",)})
        self.control = self.step._tmv_fcv_control
        self.step._tmv_open_ports = {"M": "VH_M"}
        self.control.cached.update(self.step._tmv_open_ports)
        self.good = self.step.solve(self.settings)
        self.assertFalse(self.good.warnings)
        self.warned = replace(
            self.good, link_status={**self.good.link_status, "VH_M": "OPEN", "VC_M": "OPEN"},
            warnings=("EPANET 5",), native_warning_code=5,
        )

    def test_one_revisit_per_time_across_controller_calls(self):
        step = self.step
        # Cold regulation, hot regulation, then a single retry of cold.
        first = replace(self.warned, native_warning_fcvs=("VC_M",))
        second = replace(self.warned, native_warning_fcvs=("VH_M",))
        for time_s in (0, 1):
            solved = replace(self.good, time_s=time_s)
            with patch.object(step, "solve", side_effect=[first, second, solved]) as solve:
                state = step.solve_checked(self.settings)
                self.assertEqual(solve.call_count, 3)
                self.assertEqual(state.tmv_fcv_control["candidate_solves"], 3)
                self.assertEqual(state.tmv_fcv_control["open_ports"], {"M": "VH_M"})
                self.assertTrue(state.tmv_fcv_control["warning5_retry"]["recovered"])
                self.assertEqual(self.control.cached["M"], "VH_M")
            with patch.object(step, "solve", side_effect=[first, second]) as solve:
                state = step.solve_checked(self.settings)
                self.assertEqual(solve.call_count, 2)
                self.assertEqual(state.warnings, second.warnings)
            self.assertEqual(self.control.statistics["warning5_retries"], time_s + 1)
            self.assertEqual(self.control.statistics["warning5_recoveries"], time_s + 1)
            self.assertEqual(step.time_s, time_s)
            # Restore a real EPANET state before advancing.
            self.assertFalse(step.solve_checked(self.settings).warnings)
            self.assertEqual(self.control.cached["M"], "VH_M")
            self.assertEqual(step.advance(), 1)

    def test_unresolved_warning_remains_visible_and_next_step_runs(self):
        second = replace(self.warned, warnings=("original valve warning",))
        failed = replace(self.warned, warnings=("another valve warning",))
        with patch.object(self.step, "solve", side_effect=[self.warned, second, failed]) as solve:
            result = self.step.solve_checked(self.settings)
        self.assertEqual(solve.call_count, 3)
        self.assertEqual(result.warnings, second.warnings)
        self.assertEqual(result.tmv_fcv_control["open_ports"], {"M": "VC_M"})
        event = result.tmv_fcv_control["warning5_retry"]
        self.assertEqual(event["retry_warnings"], list(failed.warnings))
        self.assertFalse(event["recovered"])
        self.assertEqual(self.step.advance(), 1)
        self.assertFalse(self.step.solve_checked(self.settings).warnings)
        self.assertEqual(self.step.time_s, 1)
        self.assertEqual(self.step.advance(), 1)

    def test_failed_optional_trial_preserves_the_balanced_state(self):
        err = HydraulicConvergenceError(0, 1, {}, "native report", "input")
        with patch.object(self.step, "solve", side_effect=[self.warned, self.warned, err]):
            result = self.step.solve_checked(self.settings)
        self.assertEqual(result.native_warning_code, 5)
        self.assertEqual(result.tmv_fcv_control["warning5_retry"]["retry_code"], 1)
        self.assertIs(result, self.step._last_converged_state)
        self.assertTrue(self.step._discarded_native_trial)
        self.assertFalse(self.step.solve_checked(self.settings).warnings)
        self.assertFalse(self.step._discarded_native_trial)
        self.assertEqual(self.step.time_s, 0)
        self.assertEqual(self.step.advance(), 1)

    def test_no_revisit_for_unrelated_native_codes_or_diagnostics(self):
        for code in (0, 4, 6):
            value = replace(self.warned, native_warning_code=code, warnings=(str(code),) if code else ())
            with patch.object(self.step, "solve", return_value=value) as solve:
                result = self.step.solve_checked(
                    self.settings, feasibility=lambda *_: (["arbitrary diagnostic"], 1, 1, 0)
                )
            self.assertEqual(solve.call_count, 2)
            self.assertEqual(result.native_warning_code, code)
        self.assertEqual(self.control.statistics["warning5_retries"], 0)

    def test_other_valve_and_single_open_inlet_are_excluded(self):
        plan = {"M": "VC_M"}
        seen = {(("M", "VC_M"),), (("M", "VH_M"),)}
        with patch.object(self.step, "solve") as solve:
            for state, settings in (
                (replace(self.warned, native_warning_fcvs=("VH_ANOTHER",)), self.settings),
                (self.warned, {**self.settings, "VH_M": 0}),
                (self.good, self.settings),
            ):
                returned, _, event = self.step._retry_warning5_inlet(state, settings, {}, plan, seen)
                self.assertIs(state, returned)
                self.assertIsNone(event)
            solve.assert_not_called()

    def test_no_regulated_solution_keeps_the_native_failure(self):
        failure = HydraulicConvergenceError(0, 110, {}, "native report", "input")
        # Both complete valve arrangements fail. An unrestricted probe
        # succeeds in between, but cannot be passed to thermal transport.
        with patch.object(self.step, "solve", side_effect=[failure, self.good, failure]):
            with self.assertRaises(HydraulicConvergenceError) as caught:
                self.step.solve_checked(self.settings)
        self.assertEqual(caught.exception.native_code, 110)
        self.assertFalse(self.step._solved)
        self.assertEqual(self.control.statistics["warning5_retries"], 0)
        self.assertEqual(self.control.statistics["unresolved_calls"], 1)
