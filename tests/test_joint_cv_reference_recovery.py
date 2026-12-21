"""Small native recovery tests; no school thermal simulation."""
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

import wntr

from thapps.hydraulics import (
    HydraulicConvergenceError,
    HydraulicStepper,
    IsolatedReferenceSession,
    epanet22_open_loss_head_m,
    propose_zero_exchange_cv_cutset,
)
from thapps.inputs import sample_patterns


def circulation_case(*, parallel=False, missing_cv=False, withdrawal=0.):
    wn = wntr.network.WaterNetworkModel()
    wn.options.hydraulic.headloss = 'D-W'
    wn.add_reservoir('SOURCE', base_head=40)
    for n in ['A', 'C', 'D', 'B']:
        wn.add_junction(n, elevation=0)
    wn.add_pipe('FEED_A', 'SOURCE', 'A', length=1, diameter=.02,
                roughness=.001, check_valve=True)
    wn.add_pipe('FEED_C', 'SOURCE', 'A' if parallel else 'C', length=1,
                diameter=.02, roughness=.001, check_valve=not missing_cv)
    wn.add_pipe('INTERNAL_CV', 'A', 'C', length=1, diameter=.02,
                roughness=.001, check_valve=True)
    wn.add_valve('V', 'C', 'D', diameter=.02, valve_type='FCV', initial_setting=.00005)
    wn.add_pipe('RETURN', 'D', 'B', length=1, diameter=.02, roughness=.001)
    wn.add_curve('CURVE', 'HEAD', [(0, 2), (.0001, 1.5), (.0002, 0)])
    wn.add_pump('P', 'B', 'A', pump_type='HEAD', pump_parameter='CURVE')
    settings = {'V': .00005}
    diagnostics = dict(requested_fcv_flows_m3_s=settings,
        fixture_requests_m3_s={'D': withdrawal}, pump_requests_m3_s={'P': .00005},
        failed_iteration_links_not_a_solution={n: dict(conducting=True, flow_m3_s=.00005)
                                             for n in wn.link_name_list})
    return wn, diagnostics


def recover(wn, diagnostics):
    raw = deepcopy(diagnostics)
    settings = diagnostics['requested_fcv_flows_m3_s']
    fixtures = diagnostics['fixture_requests_m3_s']
    pumps = diagnostics['pump_requests_m3_s']
    error = HydraulicConvergenceError(0, 1, diagnostics, '', '')
    with TemporaryDirectory() as folder:
        helper = SimpleNamespace(wn=wn, isolated_reference='source_equilibrium',
            fixture_ids=list(fixtures), time_s=0, reference_events=[], recovery_note=None,
            reuse_circulation_reference=False)
        helper._zero_draw_circulation_signature = (
            HydraulicStepper._zero_draw_circulation_signature.__get__(helper)
        )

        def solve(settings, requests):
            state = helper._reference_session.solve(wn, settings, fixtures, pumps, None,
                Path(folder), time_s=0, scale=1)
            return SimpleNamespace(pressure_reference=state['pressure_reference'],
                                   flows=state['link_flow_m3_s'])

        helper._solve_reference_state = solve
        state = HydraulicStepper._try_isolated_reference(helper, error, settings, fixtures | pumps)
    # Diagnostic rejection annotations are allowed; original failed values stay intact.
    assert diagnostics['failed_iteration_links_not_a_solution'] == raw['failed_iteration_links_not_a_solution']
    return state, error


class JointCvRecoveryChecks(unittest.TestCase):
    def assert_recovered(self, state):
        self.assertIsNotNone(state)
        self.assertAlmostEqual(state.flows['P'], .00005, places=10)
        self.assertAlmostEqual(state.flows['INTERNAL_CV'], .00005, places=10)
        self.assertEqual(state.flows['FEED_A'], 0.)
        self.assertEqual(state.flows['FEED_C'], 0.)
        proof = state.pressure_reference['failed_native_cv_hypothesis']
        self.assertEqual(proof['candidate_closed_cvs'], ['FEED_A', 'FEED_C'])
        self.assertTrue(proof['accepted_only_after_equivalence_checks'])
        self.assertLess(state.pressure_reference['maximum_exchange_m3_s'], 1e-10)

    def test_mixed_sign_inlet_leaks_are_considered_together(self):
        wn, failure = circulation_case()
        failure['failed_iteration_links_not_a_solution']['FEED_A']['flow_m3_s'] = -1e-9
        state, _ = recover(wn, failure)
        self.assert_recovered(state)

    def test_both_positive_inlet_leaks_use_joint_cutset(self):
        wn, failure = circulation_case()
        state, _ = recover(wn, failure)
        self.assert_recovered(state)
        self.assertEqual(state.pressure_reference['failed_native_cv_hypothesis']['hypothesis'],
                         'zero_exchange_cv_cutset')

    def test_parallel_source_cvs_are_not_overwritten_in_graph(self):
        wn, failure = circulation_case(parallel=True)
        state, _ = recover(wn, failure)
        self.assert_recovered(state)

    def test_three_inlets_are_one_joint_hypothesis(self):
        wn, failure = circulation_case()
        wn.add_pipe('FEED_THIRD', 'SOURCE', 'B', length=1, diameter=.02,
                    roughness=.001, check_valve=True)
        failure['failed_iteration_links_not_a_solution']['FEED_THIRD'] = dict(conducting=True, flow_m3_s=1e-6)
        state, _ = recover(wn, failure)
        self.assertIsNotNone(state)
        self.assertEqual(state.pressure_reference['failed_native_cv_hypothesis']['candidate_closed_cvs'],
                         ['FEED_A', 'FEED_C', 'FEED_THIRD'])
        self.assertAlmostEqual(state.flows['P'], .00005, places=10)

    def test_internal_circulation_cv_cannot_replace_a_source_boundary(self):
        wn, failure = circulation_case()
        self.assertEqual(propose_zero_exchange_cv_cutset(wn, failure,
            failure['requested_fcv_flows_m3_s'], failure['pump_requests_m3_s']), ['FEED_A', 'FEED_C'])

    def test_missing_source_cv_is_not_silently_inserted(self):
        wn, failure = circulation_case(missing_cv=True)
        self.assertEqual(propose_zero_exchange_cv_cutset(wn, failure,
            failure['requested_fcv_flows_m3_s'], failure['pump_requests_m3_s']), [])
        self.assertIsNone(recover(wn, failure)[0])

    def test_real_fixture_demand_cannot_be_fed_by_joint_zero_exchange_reference(self):
        wn, failure = circulation_case(withdrawal=1e-5)
        self.assertEqual(propose_zero_exchange_cv_cutset(wn, failure,
            failure['requested_fcv_flows_m3_s'], failure['pump_requests_m3_s']), [])
        self.assertIsNone(recover(wn, failure)[0])

    def test_pump_off_has_no_zero_exchange_cutset_proposal(self):
        wn, failure = circulation_case()
        self.assertEqual(propose_zero_exchange_cv_cutset(wn, failure,
            failure['requested_fcv_flows_m3_s'], {'P': 0.}), [])

    def test_cutset_does_not_override_original_equation_rejection(self):
        wn, failure = circulation_case()
        # An impossible requested circulation flow must not be rescued merely
        # because a structural CV cutset exists.
        failure['requested_fcv_flows_m3_s']['V'] = .001
        failure['pump_requests_m3_s']['P'] = .001
        state, error = recover(wn, failure)
        self.assertIsNone(state)
        self.assertEqual(error.diagnostics['isolated_reference_rejected']['hypothesis'],
                         'zero_exchange_cv_cutset')


def isolated_loop():
    """An inlet on each side of a one-way link, both at zero exchange."""
    wn, data = circulation_case()
    wn.options.hydraulic.accuracy = 1e-8
    for name in ("FEED_A", "FEED_C"):
        data["failed_iteration_links_not_a_solution"][name]["conducting"] = False
    return wn, data


def external_mixer(hot_fraction):
    """Add a cold-network withdrawal through a second, independent mixer."""
    wn, data = isolated_loop()
    for name in ("M", "X", "T", "EH", "EC"):
        wn.add_junction(name)
    wn.add_pipe("EXT", "SOURCE", "T", length=10, diameter=.02, roughness=1.5e-6)
    wn.add_pipe("OUT", "M", "X", length=1, diameter=.02, roughness=1.5e-6)
    for port, length, share in (("H", 10, hot_fraction), ("C", 1, 1 - hot_fraction)):
        wn.add_pipe("P" + port, "T", "E" + port, length=length, diameter=.01, roughness=1.5e-6)
        name = "V" + port + "_M"
        wn.add_valve(name, "E" + port, "M", diameter=.012, valve_type="FCV",
                     minor_loss=10, initial_setting=0)
        data["requested_fcv_flows_m3_s"][name] = share * .0001
    data["fixture_requests_m3_s"]["X"] = .0001
    for link in wn.link_name_list:
        data["failed_iteration_links_not_a_solution"].setdefault(
            link, dict(conducting=True, flow_m3_s=0.)
        )
    return wn, data


class ReconstructedControlChecks(unittest.TestCase):
    def snapshot(self, wn, data, *, session=None, open_ports=None, scale=2):
        if session is None:
            session = IsolatedReferenceSession(data, reference_mode="source_equilibrium")
        with TemporaryDirectory() as folder:
            return session.solve(
                wn, data["requested_fcv_flows_m3_s"], data["fixture_requests_m3_s"],
                data["pump_requests_m3_s"], None, folder, time_s=0, scale=scale,
                open_ports=open_ports,
            )

    def test_cold_draw_and_mixed_draw_recover_and_resume_the_full_network(self):
        for share, opened in ((0., "VC_M"), (.5, "VH_M"), (1., "VH_M")):
            wn, data = external_mixer(share)
            row = data["fixture_requests_m3_s"] | data["pump_requests_m3_s"]
            schedule = sample_patterns(pd.DataFrame([row, row], index=[0, 1]), 1, 1, note=None)
            settings = data["requested_fcv_flows_m3_s"]
            with self.subTest(share=share), HydraulicStepper(
                wn, schedule, zero_fcv_mode="closed", numerical_length_scale=2,
                failure_recovery="cold_restart_once", isolated_reference="source_equilibrium",
            ) as step:
                step.configure_single_regulated_tmvs({"M": ("X",)})
                # Inject a failure only in the original project. The reduced
                # network and the following full solve use real EPANET.
                error = HydraulicConvergenceError(0, 110, data, "", "")
                with patch.object(step, "_run_native_once", side_effect=error), patch.object(
                    step, "_try_forward_seed", return_value=None
                ):
                    state = step.solve_checked(settings)
                self.assertEqual(state.pressure_reference["open_fcvs"], [opened])
                self.assertEqual(state.link_status[opened], "OPEN")
                self.assertEqual(state.fcv_setting_m3_s[opened], 0.)
                self.assertFalse(state.warnings)
                self.assertAlmostEqual(state.node_demand_m3_s["SOURCE"], -.0001, delta=2e-9)
                self.assertAlmostEqual(sum(state.node_demand_m3_s.values()), 0., delta=2e-9)
                self.assertAlmostEqual(state.link_flow_m3_s["EXT"], .0001, delta=2e-9)
                self.assertEqual(state.link_flow_m3_s["FEED_A"], 0.)
                self.assertEqual(state.link_flow_m3_s["FEED_C"], 0.)
                self.assertLess(state.pressure_reference["maximum_exchange_m3_s"], 1e-10)
                self.assertEqual(step.advance(), 1)
                full = step.solve_checked(settings)
                self.assertIsNone(full.pressure_reference)
                self.assertEqual(full.time_s, 1)
                self.assertAlmostEqual(state.node_head_m["X"], full.node_head_m["X"], delta=1e-4)
                for name in ("VH_M", "VC_M", "P"):
                    self.assertAlmostEqual(state.link_flow_m3_s[name],
                                           full.link_flow_m3_s[name], delta=2e-9)

    def test_external_cache_distinguishes_probe_and_regulating_ports(self):
        wn, data = external_mixer(.5)
        session = IsolatedReferenceSession(data, reference_mode="source_equilibrium")
        def solve(ports):
            return self.snapshot(wn, data, session=session, open_ports={"M": ports})
        probe = solve(("VH_M", "VC_M"))
        regulated = solve("VH_M")
        cached = solve("VH_M")
        self.assertLess(probe["link_flow_m3_s"]["VH_M"], .00004)
        self.assertAlmostEqual(regulated["link_flow_m3_s"]["VH_M"], .00005, delta=2e-9)
        self.assertEqual(regulated["pressure_reference"]["external_native_solves"], 1)
        self.assertEqual(cached["pressure_reference"]["external_native_solves"], 0)
        self.assertEqual(cached["node_demand_m3_s"], regulated["node_demand_m3_s"])
        self.assertEqual(cached["link_flow_m3_s"], regulated["link_flow_m3_s"])
        self.assertEqual(wn.get_link("VH_M").initial_status.name.upper(), "ACTIVE")

    def test_real_external_warning_is_retained(self):
        wn, data = external_mixer(.5)
        state = self.snapshot(wn, data, open_ports={"M": "VC_M"})
        self.assertEqual(state["pressure_reference"]["external_native_code"], 5)
        self.assertTrue(state["pressure_reference"]["external_native_warnings"])
        self.assertLess(state["link_flow_m3_s"]["VH_M"], .00004)

    def test_open_internal_port_retains_its_resistance(self):
        wn, data = isolated_loop()
        wn.add_junction("Z")
        wn.get_link("RETURN").start_node = wn.get_node("Z")
        wn.add_valve("VD", "D", "Z", valve_type="FCV", diameter=.012,
                     minor_loss=10., initial_setting=5e-5)
        data["requested_fcv_flows_m3_s"]["VD"] = 5e-5
        data["failed_iteration_links_not_a_solution"]["VD"] = dict(conducting=True, flow_m3_s=5e-5)
        for scale in (1, 2, 10):
            with self.subTest(scale=scale):
                state = self.snapshot(wn, data, open_ports={"Z": "VD"}, scale=scale)
                self.assertEqual(state["link_status"]["VD"], "OPEN")
                heads = state["node_head_m"]
                self.assertAlmostEqual(heads["D"] - heads["Z"],
                                       epanet22_open_loss_head_m(5e-5, .012, 10), delta=1e-7)

    def test_two_inlets_with_a_shared_contact_use_the_limiting_source(self):
        for first, second in ((40., 41.), (41., 40.), (40., 40.)):
            wn, data = isolated_loop()
            wn.get_link("FEED_C").end_node = wn.get_node("A")
            wn.get_node("SOURCE").base_head = first
            wn.add_reservoir("R2", base_head=second)
            wn.get_link("FEED_C").start_node = wn.get_node("R2")
            with self.subTest(heads=(first, second)):
                state = self.snapshot(wn, data)
                self.assertEqual(state["node_head_m"]["A"], max(first, second))
                contacts = state["pressure_reference"]["components"][0]["source_contacts"]
                selected = [c for c in contacts if c["selected_reference"]]
                self.assertEqual(len(selected), 1)
                self.assertEqual(selected[0]["source_head_m"], max(first, second))
                for contact in contacts:
                    self.assertEqual(state["link_flow_m3_s"][contact["source_cv"]], 0.)
                    if contact["source_head_m"] < max(first, second):
                        self.assertEqual(contact["validated_cv_status"], "CLOSED")

    def test_a_stopped_external_pump_does_not_restart_at_its_inp_default(self):
        wn, data = external_mixer(0.)
        wn.add_pump("P2", "SOURCE", "T", pump_type="HEAD", pump_parameter="CURVE")
        data["pump_requests_m3_s"]["P2"] = 0.
        data["failed_iteration_links_not_a_solution"]["P2"] = dict(conducting=True, flow_m3_s=0.)
        state = self.snapshot(wn, data, open_ports={"M": "VC_M"})
        self.assertEqual(state["link_status"]["P2"], "CLOSED")
        self.assertEqual(state["link_flow_m3_s"]["P2"], 0.)
        self.assertAlmostEqual(state["node_demand_m3_s"]["SOURCE"], -.0001, delta=2e-9)

    def test_reference_reuse_recalculates_the_split_and_ends_at_pump_stop(self):
        wn, data = isolated_loop()
        wn.add_valve("W", "C", "D", diameter=.02, valve_type="FCV", minor_loss=1.,
                     initial_setting=0.)
        data["failed_iteration_links_not_a_solution"]["W"] = dict(conducting=True, flow_m3_s=0.)
        data["requested_fcv_flows_m3_s"] = {"V": 3e-5, "W": 2e-5}
        flows = pd.DataFrame({"P": [5e-5, 5e-5, 0.], "D": [0., 0., 0.]}, index=[0, 1, 2])
        schedule = sample_patterns(flows, 1, 2, note=None)
        with HydraulicStepper(
            wn, schedule, zero_fcv_mode="closed", failure_recovery="cold_restart_once",
            isolated_reference="source_equilibrium", stationary_zero_flow=True,
        ) as step:
            error = HydraulicConvergenceError(0, 110, data, "", "")
            with patch.object(step, "_run_native_once", side_effect=error):
                first = step.solve_checked(data["requested_fcv_flows_m3_s"])
            self.assertEqual(first.link_flow_m3_s["V"], 3e-5)
            self.assertEqual(step.advance(), 1)
            second = step.solve_checked({"V": 1e-5, "W": 4e-5})
            self.assertEqual(step.circulation_reference_reuses, 1)
            self.assertTrue(second.pressure_reference["circulation_reused_session"])
            self.assertEqual(second.link_flow_m3_s["V"], 1e-5)
            self.assertEqual(second.link_flow_m3_s["W"], 4e-5)
            self.assertAlmostEqual(second.link_flow_m3_s["P"], 5e-5, delta=1e-10)
            self.assertEqual(step.advance(), 1)
            idle = step.solve_checked({"V": 0., "W": 0.})
            self.assertIsNone(idle.pressure_reference)
            self.assertTrue(all(q == 0. for q in idle.link_flow_m3_s.values()))

    def test_unmanaged_pump_keeps_the_original_failure(self):
        wn, data = circulation_case()
        data["pump_requests_m3_s"].clear()
        state, original = recover(wn, data)
        self.assertIsNone(state)
        self.assertEqual(original.native_code, 1)
        self.assertIn("each pump", original.diagnostics["isolated_reference_rejected"]["reason"])


if __name__ == '__main__':
    unittest.main()
