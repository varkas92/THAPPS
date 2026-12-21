"""Bounded cold recovery on tiny native EPANET networks; no school simulations."""
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import wntr
from wntr.epanet.exceptions import EpanetException
from wntr.epanet.toolkit import ENepanet
from wntr.epanet.util import EN

from tests.support.coupled_tmvs import circulation_case
from thapps.coupled import CouplingOptions, _feasibility, run_coupled
from thapps.hydraulics import HydraulicConvergenceError, HydraulicStepper
from thapps.inputs import sample_patterns
from thapps.temperature import ThermalOptions


def settings(fixture_Lmin=0):
    return {"VH_TMV_LOCAL": fixture_Lmin/60000, "VC_TMV_LOCAL": 0.0,
        "VH_TMV_CENTRAL": (1+fixture_Lmin)/120000, "VC_TMV_CENTRAL": (1+fixture_Lmin)/120000}


class HydraulicRecoveryChecks(unittest.TestCase):
    def step(self, duration=6, max_restarts=3):
        wn, _, _ = circulation_case()
        frame = pd.DataFrame({"S1": [0., .5/60000, 0., .2/60000],
            "P_CIRC": [1/60000]*4}, index=[0, 2, 4, 6])
        return HydraulicStepper(wn, sample_patterns(frame, 2, duration, note=None),
            detailed_status=True, numerical_length_scale=10, zero_fcv_mode="closed",
            boundary_links=("SOURCE",), failure_recovery="cold_restart_once", max_restarts=max_restarts)

    def fail_this_project(self, step, code=110):
        native = step._api.ENrunH
        def fail():
            native()
            step._api.errcode = code
            step._api._error()
        return patch.object(step._api, "ENrunH", side_effect=fail)

    def test_restart_keeps_absolute_clock_patterns_settings_and_next_interval(self):
        with self.step() as step:
            step.solve(settings())
            self.assertEqual(step.advance(), 2)
            network = step.wn
            original_schedule = step.schedule.flows.copy(deep=True)
            with self.fail_this_project(step), self.assertLogs("wntr.epanet.toolkit", level="ERROR"):
                state = step.solve(settings(.5))
            self.assertEqual(state.time_s, 2)
            self.assertIs(step.wn, network)
            self.assertEqual(step._api.ENgettimeparam(EN.HTIME), 0)
            self.assertEqual(step._native_time_origin_s, 2)
            self.assertEqual(state.fixture_requests_m3_s["S1"], .5/60000)
            self.assertAlmostEqual(state.link_flow_m3_s["S1"] if "S1" in state.link_flow_m3_s else
                state.node_demand_m3_s["S1"], .5/60000, delta=2e-8)
            for name, target in settings(.5).items():
                self.assertAlmostEqual(state.fcv_setting_m3_s[name], target)
            self.assertEqual(len(step.recovery_events), 1)
            event = step.recovery_events[0]
            self.assertEqual(event["time_s"], 2)
            self.assertEqual(event["outcome"], "NATIVE_CONVERGED_PENDING_PHYSICAL_CHECKS")
            self.assertIn("[PIPES]", event["original_failure"]["inp_text"])
            self.assertTrue(step.schedule.flows.equals(original_schedule))
            self.assertEqual(step.advance(), 2)
            self.assertEqual(step.solve(settings()).time_s, 4)
            self.assertEqual(step.advance(), 2)
            self.assertEqual(step.solve(settings(.2)).time_s, 6)
            self.assertEqual(step.advance(), 0)

    def test_three_hundred_second_time_does_not_require_replaying_earlier_steps(self):
        wn, _, _ = circulation_case()
        schedule = sample_patterns(pd.DataFrame({"S1": [0.], "P_CIRC": [1/60000]}, index=[0]), 300, 600, note=None)
        with HydraulicStepper(wn, schedule, numerical_length_scale=10, zero_fcv_mode="closed",
                failure_recovery="cold_restart_once") as step:
            step.solve(settings())
            self.assertEqual(step.advance(), 300)
            with self.fail_this_project(step), self.assertLogs("wntr.epanet.toolkit", level="ERROR"):
                state = step.solve(settings())
            self.assertEqual(state.time_s, 300)
            self.assertEqual(step._api.ENgettimeparam(EN.HTIME), 0)
            self.assertEqual(step.advance(), 300)
            self.assertEqual(step.solve(settings()).time_s, 600)

    def test_one_retry_only_and_both_failures_are_retained(self):
        original = ENepanet.ENrunH
        calls = []
        def fail(api):
            original(api)
            calls.append(1)
            api.errcode = 110
            api._error()
        with self.step() as step, patch.object(ENepanet, "ENrunH", new=fail), \
                self.assertLogs("wntr.epanet.toolkit", level="ERROR"):
            with self.assertRaises(HydraulicConvergenceError) as caught:
                step.solve(settings())
            self.assertEqual(len(calls), 2)
            self.assertEqual(step.recovery_events[0]["outcome"], "FAILED")
            self.assertIn("failure_before_cold_restart", caught.exception.diagnostics)
            self.assertIn("[PIPES]", caught.exception.diagnostics["failure_before_cold_restart"]["inp_text"])

    def test_budget_replenishes_after_physical_time_advances(self):
        with self.step(max_restarts=1) as step:
            with self.fail_this_project(step), self.assertLogs("wntr.epanet.toolkit", level="ERROR"):
                step.solve(settings())
            step.advance()
            with self.fail_this_project(step), self.assertLogs("wntr.epanet.toolkit", level="ERROR"):
                state=step.solve(settings(.5))
            self.assertEqual(state.time_s,2)
            self.assertEqual(len(step.recovery_events),2)
            self.assertEqual([event['restart_at_current_time'] for event in step.recovery_events],[1,1])
            self.assertEqual(step.maximum_restarts_at_one_time,1)
            self.assertEqual(len(list(Path(step._temp.name).glob('native_project'))),1)

    def test_internal_trials_at_the_same_physical_time_share_the_budget(self):
        with self.step(max_restarts=1) as step:
            with self.fail_this_project(step), self.assertLogs('wntr.epanet.toolkit',level='ERROR'):
                step.solve(settings())
            with self.fail_this_project(step), self.assertLogs('wntr.epanet.toolkit',level='ERROR'):
                with self.assertRaises(HydraulicConvergenceError) as caught:
                    step.solve(settings())
            self.assertEqual(caught.exception.diagnostics['cold_restart_budget_exhausted'],1)
            self.assertEqual(caught.exception.diagnostics['cold_restart_budget_scope'],'physical_hydraulic_time')
            self.assertEqual(caught.exception.diagnostics['cold_restart_budget_time_s'],0)
            self.assertEqual(len(step.recovery_events),1)

    def test_coupled_legacy_global_budget_does_not_override_the_small_step_budget(self):
        options=CouplingOptions(hydraulic_max_restarts=1000)
        self.assertEqual(options.hydraulic_max_restarts_per_step,3)
        for value in (0,True,1.5):
            with self.subTest(value=value),self.assertRaises(ValueError):
                CouplingOptions(hydraulic_max_restarts_per_step=value)

    def test_unrelated_native_error_is_not_retried(self):
        with self.step() as step, self.fail_this_project(step, code=103), \
                self.assertLogs("wntr.epanet.toolkit", level="ERROR"):
            with self.assertRaises(EpanetException):
                step.solve(settings())
            self.assertFalse(step.recovery_events)

    def test_unbalanced_warning_one_gets_a_bounded_fresh_retry_and_preserves_code(self):
        with self.step() as step:
            step.solve(settings());step.advance()
            original=step._api.ENrunH
            def unbalanced():
                t=original();step._api.errcode=1;return t
            with patch.object(step._api,'ENrunH',side_effect=unbalanced):
                state=step.solve(settings(.5))
            self.assertEqual(state.time_s,2)
            self.assertAlmostEqual(state.node_demand_m3_s['S1'],.5/60000,delta=2e-8)
            self.assertEqual(len(step.recovery_events),1)
            event=step.recovery_events[0]
            self.assertEqual(event['native_code'],1)
            self.assertEqual(event['original_failure']['diagnostics']['native_code'],1)
            self.assertEqual(event['restart_at_current_time'],1)
            self.assertEqual(step.advance(),2)
            self.assertEqual(step.solve(settings()).time_s,4)

    def test_repeated_unbalanced_warning_is_not_accepted_and_retries_only_once(self):
        original=ENepanet.ENrunH;calls=[]
        def unbalanced(api):
            t=original(api);calls.append(1);api.errcode=1;return t
        with self.step() as step,patch.object(ENepanet,'ENrunH',new=unbalanced):
            with self.assertRaises(HydraulicConvergenceError) as caught:
                step.solve(settings())
            self.assertEqual(caught.exception.native_code,1)
            self.assertEqual(len(calls),2)
            self.assertEqual(len(step.recovery_events),1)
            self.assertEqual(step.recovery_events[0]['outcome'],'FAILED')

    def test_warning_two_and_disabled_warning_one_are_not_silently_recovered(self):
        for code,recovery in [(2,'cold_restart_once'),(1,'none')]:
            with self.subTest(code=code,recovery=recovery),self.step() as step:
                step.failure_recovery=recovery;original=step._api.ENrunH
                def unresolved():
                    t=original();step._api.errcode=code;return t
                with patch.object(step._api,'ENrunH',side_effect=unresolved):
                    with self.assertRaises(HydraulicConvergenceError):step.solve(settings())
                self.assertFalse(step.recovery_events)

    def test_warning_one_retry_does_not_certify_an_inadequate_pump(self):
        with self.step() as step:
            original=step._api.ENrunH
            def unbalanced():
                t=original();step._api.errcode=1;return t
            target={**settings(),'VH_TMV_CENTRAL':10/60000,'VC_TMV_CENTRAL':10/60000}
            with patch.object(step._api,'ENrunH',side_effect=unbalanced):
                try:state=step.solve(target,pump_requests_m3_s={'P_CIRC':20/60000})
                except HydraulicConvergenceError:return
            issues,*_=_feasibility(state,step.wn,{},CouplingOptions(),target)
            self.assertTrue(issues)

    def test_warning_one_recovery_preserves_the_full_thermal_clock_and_results(self):
        wn,inputs,props=circulation_case()
        opts=CouplingOptions(zero_fcv_mode='closed',circulation_mode='demand_compensated',
            hydraulic_failure_recovery='cold_restart_once')
        heat=ThermalOptions(radial=True,axial_conduction=True,axial_convection=True)
        reference=run_coupled(wn,inputs,props,duration_s=4,time_step_s=1,note=None,
            coupling_options=opts,thermal_options=heat)
        original=ENepanet.ENrunH;injected=[]
        def once(api):
            t=original(api)
            if t==2 and not injected:injected.append(t);api.errcode=1
            return t
        with patch.object(ENepanet,'ENrunH',new=once):
            recovered=run_coupled(wn,inputs,props,duration_s=4,time_step_s=1,note=None,
                coupling_options=opts,thermal_options=heat)
        self.assertEqual(injected,[2])
        self.assertEqual(list(recovered.results.node['pressure'].index),list(range(5)))
        self.assertEqual(recovered.summary['thermal_transport_steps'],4)
        self.assertEqual(recovered.summary['hydraulic_restart_count'],1)
        for a,b in zip(recovered.temperatures['links'],reference.temperatures['links']):
            for n in a:self.assertAlmostEqual(a[n],b[n],delta=1e-4)

    def test_retry_convergence_does_not_certify_an_inadequate_pump(self):
        with self.step() as step:
            # Demand well outside the supplied pump curve: the recovered state
            # must still fail the physical achieved-flow checks.
            target = {**settings(), "VH_TMV_CENTRAL": 10/60000, "VC_TMV_CENTRAL": 10/60000}
            with self.fail_this_project(step), self.assertLogs("wntr.epanet.toolkit", level="ERROR"):
                try:
                    state = step.solve(target, pump_requests_m3_s={"P_CIRC": 20/60000})
                except HydraulicConvergenceError:
                    return
            issues, *_ = _feasibility(state, step.wn, {}, CouplingOptions(), target)
            self.assertTrue(issues)

    def test_recovery_rejects_incomplete_fcv_requests(self):
        with self.step() as step:
            with self.assertRaisesRegex(ValueError, "every FCV"):
                step.solve({"VH_TMV_CENTRAL": .5/60000})

    def test_time_dependent_native_models_are_explicitly_rejected(self):
        wn, _, _ = circulation_case()
        schedule = sample_patterns(pd.DataFrame({"S1": [0.], "P_CIRC": [1/60000]}, index=[0]), 1, 2, note=None)
        wn.add_pattern("HEAD_VAR", [1, 1.1])
        wn.get_node("R").head_timeseries.pattern_name = "HEAD_VAR"
        with self.assertRaisesRegex(ValueError, "constant source heads"):
            HydraulicStepper(wn, schedule, failure_recovery="cold_restart_once")
        wn.get_node("R").head_timeseries.pattern_name = None
        condition = wntr.network.controls.SimTimeCondition(wn, "=", 1)
        action = wntr.network.controls.ControlAction(wn.get_link("P_CIRC"), "status", wntr.network.LinkStatus.Closed)
        wn.add_control("native_time", wntr.network.controls.Control(condition, action))
        with self.assertRaisesRegex(ValueError, "native controls"):
            HydraulicStepper(wn, schedule, failure_recovery="cold_restart_once")

    def test_full_thermal_run_keeps_time_and_heat_evolution_after_injected_error(self):
        wn, inputs, props = circulation_case()
        inputs.patterns = pd.DataFrame({"S1": [0., 3/60000, 6/60000, 0.],
            "P_CIRC": [1/60000]*4}, index=[0, 2, 4, 6])
        opts = CouplingOptions(zero_fcv_mode="closed", circulation_mode="demand_compensated",
            tmv_fcv_control="single_regulated", hydraulic_failure_recovery="cold_restart_once")
        thermal = ThermalOptions(radial=True, axial_conduction=True, axial_convection=True)
        baseline = run_coupled(wn, inputs, props, duration_s=8, time_step_s=1, note=None,
            coupling_options=opts, thermal_options=thermal)
        original = ENepanet.ENrunH
        injected = []
        def once(api):
            time = original(api)
            if time == 3 and not injected:
                injected.append(time)
                api.errcode = 110
                api._error()
            return time
        with patch.object(ENepanet, "ENrunH", new=once), self.assertLogs("wntr.epanet.toolkit", level="ERROR"):
            recovered = run_coupled(wn, inputs, props, duration_s=8, time_step_s=1, note=None,
                coupling_options=opts, thermal_options=thermal)
        self.assertEqual(injected, [3])
        self.assertEqual(list(recovered.results.node["pressure"].index), list(range(9)))
        self.assertEqual(recovered.summary["hydraulic_restart_count"], 1)
        event = recovered.summary["hydraulic_recovery_events"][0]
        self.assertIn("TMV_CENTRAL", event["original_failure"]["diagnostics"]["requested_tmv_states"])
        self.assertEqual(event["outcome"], "CONVERGED_FEASIBLE" if not event["physical_check_issues"] else "CONVERGED_INFEASIBLE")
        import json
        json.dumps(recovered.summary, allow_nan=False)
        self.assertEqual(recovered.summary["internal_hydraulic_solves"], baseline.summary["internal_hydraulic_solves"])
        self.assertEqual(recovered.summary["thermal_transport_steps"], baseline.summary["thermal_transport_steps"])
        for actual, expected in zip(recovered.temperatures["links"], baseline.temperatures["links"]):
            for name in actual:
                self.assertAlmostEqual(actual[name], expected[name], delta=1e-4)
        self.assertAlmostEqual(recovered.heat["HWH_1"]["heater_heat_added"][-1],
            baseline.heat["HWH_1"]["heater_heat_added"][-1], delta=1)

    def test_invalid_recovery_options_are_rejected(self):
        for key, value in (("hydraulic_failure_recovery", "forever"), ("hydraulic_max_restarts", 0),
                ("hydraulic_max_restarts", True)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                CouplingOptions(**{key: value})


if __name__ == "__main__":
    unittest.main()
