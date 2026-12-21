"""Small synthetic zero-port regressions and failure-capture checks only."""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from tests.support.coupled_tmvs import hierarchical_case
from tests.support.tap_fixture import TapArrival, _dummy_case, isolate_outlet
from thapps.coupled import CouplingOptions, run_coupled
from thapps.hydraulics import HydraulicConvergenceError, HydraulicStepper
from thapps.inputs import sample_patterns
from thapps.results import save_hydraulic_failure
from tests.support.thermal_stability import make_context, pair_context
from thapps.temperature import (
    ThermalOptions, TransportOptions, advance_heat_exchange, advance_thermal_interval,
    initialise_temperature, make_package, suppressed_convection_diagnostics,
)

NO_HEAT = ThermalOptions(radial=False, axial_conduction=False, axial_convection=False)


class ClosedValveHeatChecks(unittest.TestCase):
    """Separate hydraulic closure from zero flow and from conduction."""

    @staticmethod
    def inlet(*, separate=True, wall=0., parallel=False, method="implicit"):
        nodes = {"A": (-.1, 0, 0), "B": (0, 0, 0), "C": (0, 0, 0), "D": (.1, 0, 0)}
        pipes = [dict(name=n, start=u, end=v, length=.1, diameter=.01, initial=t,
                      insulation=0., wall=wall)
                 for n, u, v, t in (("L", "A", "B", 60.), ("R", "C", "D", 20.))]
        opt = ThermalOptions(radial=False, axial_conduction=wall > 0,
                             separate_pipe_wall=separate, integration_method=method,
                             max_temperature_change_K=100.)
        ctx = make_context(nodes, pipes, options=opt)
        for name in (("V", "Bypass") if parallel else ("V",)):
            ctx.wn.add_valve(name, "B", "C", diameter=.01, valve_type="FCV", initial_setting=0.)
        initialise_temperature(ctx)
        return ctx

    def test_closed_inlet_reopens_and_zero_flow_is_not_closure(self):
        for separate, method in ((True, "implicit"), (False, "implicit"), (False, "explicit")):
            with self.subTest(separate=separate, method=method):
                ctx = self.inlet(separate=separate, method=method)
                for status in ("CLOSED", "OPEN", "CLOSED", "ACTIVE", 0, 1, "CLOSED", None):
                    state = {"V": status} if status is not None else None
                    step = advance_heat_exchange(ctx, {}, .1, link_status=state)
                    self.assertAlmostEqual(sum(step.net_heat_J.values()), 0., places=9)
                    if status in ("CLOSED", 0):
                        self.assertEqual(step.net_heat_J["R"], 0.)
                    else:
                        self.assertGreater(step.net_heat_J["R"], 0.)

    def test_closure_keeps_thermal_conduction(self):
        for separate in (True, False):
            ctx = self.inlet(separate=separate, wall=.001)
            other = self.inlet(separate=separate, wall=.001)
            closed = advance_heat_exchange(ctx, {}, 1., link_status={"V": "CLOSED"})
            reference = advance_heat_exchange(
                other, {}, 1., options=replace(other.thermal_options, axial_convection=False)
            )
            self.assertGreater(closed.net_heat_J["R"], 0.)
            self.assertEqual(closed.net_heat_J, reference.net_heat_J)
            if separate:
                self.assertGreater(ctx.wn.get_link("R").pipe_wall_temperature, 20.)

    def test_second_route_still_connects_the_two_pipe_ends(self):
        ctx = self.inlet(parallel=True)
        for other in ("CLOSED", "ACTIVE", "OPEN", "CLOSED"):
            step = advance_heat_exchange(
                ctx, {}, .1, link_status={"V": "CLOSED", "Bypass": other}
            )
            self.assertEqual(step.net_heat_J["R"] > 0., other != "CLOSED")

    def test_only_the_closed_mixer_inlet_is_isolated(self):
        for separate in (True, False):
            ctx = self.inlet(separate=separate)
            ctx.wn.add_junction("X", coordinates=(-.1, .1))
            ctx.wn.add_junction("Y", coordinates=(0, .1))
            ctx.wn.add_pipe("Side", "X", "Y", length=.1, diameter=.01)
            ctx.pipes_df.loc["Side"] = ctx.pipes_df.loc["L"].copy()
            ctx.pipes_df.loc["Side", ["ID", "initial_T_C"]] = ["Side", 10.]
            ctx.wn.add_valve("SideV", "Y", "C", diameter=.01, valve_type="FCV",
                             initial_setting=0.)
            initialise_temperature(ctx)
            # Reverse parcel storage to ensure gating follows physical ends.
            hot = ctx.wn.get_link("L")
            hot.start_node_packages = "B"
            hot.packages = [make_package(hot.volume / 2, t, "L") for t in (60., 30.)]
            settings = {"V": "CLOSED", "SideV": "ACTIVE"}
            step = advance_heat_exchange(ctx, {}, .1, link_status=settings)
            self.assertAlmostEqual(step.net_heat_J["L"], 0., places=10)
            self.assertLess(hot.packages[0]["temperature"], 60.)
            self.assertLess(step.net_heat_J["R"], 0.)
            self.assertGreater(step.net_heat_J["Side"], 0.)
            settings.update(V="ACTIVE", SideV="CLOSED")
            step = advance_heat_exchange(ctx, {}, .1, link_status=settings)
            self.assertGreater(step.net_heat_J["R"], 0.)
            self.assertEqual(step.net_heat_J["Side"], 0.)

    def test_richardson_diagnostic_and_transport_use_live_status(self):
        for method in ("sequential", "residence_reference"):
            ctx = self.inlet()
            ctx.thermal_options = replace(ctx.thermal_options, axial_convection_mode="richardson")
            for status in ("CLOSED", "OPEN"):
                state = {"V": status}
                samples = suppressed_convection_diagnostics(ctx, {"L": 1e-8}, link_status=state)
                self.assertEqual(len(samples), int(status == "OPEN"))
                if samples:
                    self.assertTrue(samples[0]["exchange_enabled"])
                step = advance_thermal_interval(
                    ctx, dict.fromkeys(ctx.wn.link_name_list, 0.), {}, .1,
                    options=TransportOptions(advection_method=method), link_status=state
                )
                self.assertEqual(step.net_heat_J["R"] > 0., status == "OPEN")

    def test_status_table_is_sampled_at_the_start_of_each_interval(self):
        from types import SimpleNamespace
        from thapps.temperature import get_temp_dics

        ctx = self.inlet()
        ctx.duration, ctx.time_step = 2, 1
        flow = pd.DataFrame(0., columns=ctx.wn.link_name_list, index=[0])
        demand = pd.DataFrame(0., columns=ctx.wn.node_name_list, index=[0])
        status = pd.DataFrame({"V": [0, 1]}, index=[0, 1])
        data = SimpleNamespace(link={"flowrate": flow, "status": status}, node={"demand": demand})
        history = get_temp_dics(data, ctx)["temperatures"]["links"]
        self.assertEqual(history[1]["R"], 20.)
        self.assertGreater(history[2]["R"], 20.)


class CheckValveHeatChecks(unittest.TestCase):
    """A check valve occupies a port of a finite pipe, never its whole volume."""

    @staticmethod
    def pair(*, separate=True, method="implicit", conduction=False):
        opt = ThermalOptions(radial=False, axial_conduction=conduction,
                             separate_pipe_wall=separate, integration_method=method,
                             max_temperature_change_K=100.)
        ctx = pair_context(options=opt)
        ctx.wn.get_link("P1").check_valve = True
        initialise_temperature(ctx)
        return ctx

    def test_seat_preserves_storage_and_reopens(self):
        for separate, method in ((True, "implicit"), (False, "implicit"), (False, "explicit")):
            with self.subTest(separate=separate, method=method):
                ctx = self.pair(separate=separate, method=method)
                pipe = ctx.wn.get_link("P1")
                volume = pipe.volume
                for status in ("CLOSED", "OPEN", 0, 1, "CLOSED", None):
                    state = {"P1": status} if status is not None else None
                    step = advance_heat_exchange(ctx, {}, .1, link_status=state)
                    self.assertEqual(step.net_heat_J["P2"] > 0., status not in ("CLOSED", 0))
                    self.assertAlmostEqual(sum(step.net_heat_J.values()), 0., places=9)
                    self.assertEqual(pipe.volume, volume)
                    self.assertIsNone(pipe._entry_sections)
                    self.assertEqual([p["volume"] for p in pipe.packages], [volume])
                    self.assertEqual((ctx.wn.num_pipes, ctx.wn.num_nodes), (2, 3))

    def test_closure_retains_conduction_and_internal_exchange(self):
        for separate in (True, False):
            ctx = self.pair(separate=separate, conduction=True)
            other = self.pair(separate=separate, conduction=True)
            closed = advance_heat_exchange(ctx, {}, .1, link_status={"P1": "CLOSED"})
            reference = advance_heat_exchange(
                other, {}, .1, options=replace(other.thermal_options, axial_convection=False)
            )
            self.assertGreater(closed.net_heat_J["P2"], 0.)
            self.assertEqual(closed.net_heat_J, reference.net_heat_J)
            if separate:
                self.assertGreater(ctx.wn.get_link("P2").pipe_wall_temperature, 20.)

            ctx = self.pair(separate=separate)
            pipe = ctx.wn.get_link("P1")
            pipe.start_node_packages = pipe.end_node_name
            pipe.packages = [make_package(pipe.volume / 2, t, "P1") for t in (70., 30.)]
            step = advance_heat_exchange(ctx, {}, .1, link_status={"P1": "CLOSED"})
            self.assertLess(pipe.packages[0]["temperature"], 70.)
            self.assertGreater(pipe.packages[1]["temperature"], 30.)
            self.assertEqual(step.net_heat_J["P2"], 0.)
            self.assertAlmostEqual(sum(step.net_heat_J.values()), 0., places=9)

    def test_only_the_downstream_port_closes_at_a_tee(self):
        nodes = {"A": (-.2, 0, 0), "B": (-.1, 0, 0), "C": (0, 0, 0),
                 "D": (.1, 0, 0), "E": (0, .1, 0)}
        pipes = [dict(name=k, start=a, end=b, initial=t, length=.1, diameter=.01, wall=0.)
                 for k, a, b, t in (("up", "A", "B", 60.), ("cv", "B", "C", 40.),
                                    ("out", "C", "D", 25.), ("side", "E", "C", 10.))]
        for separate in (True, False):
            ctx = make_context(nodes, pipes, options=ThermalOptions(
                radial=False, axial_conduction=False, separate_pipe_wall=separate,
                integration_method="implicit", max_temperature_change_K=100.))
            ctx.wn.get_link("cv").check_valve = True
            initialise_temperature(ctx)
            heat = advance_heat_exchange(ctx, {}, .1, link_status={"cv": "CLOSED"}).net_heat_J
            self.assertGreater(heat["cv"], 0.)
            self.assertGreater(heat["side"], 0.)
            self.assertAlmostEqual(heat["up"] + heat["cv"], 0., places=9)
            self.assertAlmostEqual(heat["out"] + heat["side"], 0., places=9)

    def test_check_valve_and_fcv_in_series(self):
        ctx = ClosedValveHeatChecks.inlet()
        ctx.wn.get_link("L").check_valve = True
        initialise_temperature(ctx)
        for cv, fcv in ((0, 1), (1, 0), (1, 1), (0, 0), (1, 1)):
            state = {"L": cv, "V": fcv}
            samples = suppressed_convection_diagnostics(ctx, {"R": 1e-8}, link_status=state)
            self.assertEqual(bool(samples), bool(cv and fcv))
            step = advance_heat_exchange(ctx, {}, .1, link_status=state)
            self.assertEqual(step.net_heat_J["R"] > 0., bool(cv and fcv))

    def test_saved_status_with_only_check_valves(self):
        from types import SimpleNamespace
        from thapps.temperature import get_temp_dics

        ctx = self.pair()
        ctx.duration, ctx.time_step = 2, 1
        flow = pd.DataFrame(0., columns=ctx.wn.link_name_list, index=[0])
        demand = pd.DataFrame(0., columns=ctx.wn.node_name_list, index=[0])
        status = pd.DataFrame({"P1": [0, 1]}, index=[0, 1])
        data = SimpleNamespace(link={"flowrate": flow, "status": status}, node={"demand": demand})
        history = get_temp_dics(data, ctx)["temperatures"]["links"]
        self.assertEqual(history[1]["P2"], 20.)
        self.assertGreater(history[2]["P2"], 20.)


class ZeroFCVChecks(unittest.TestCase):
    def test_idle_child_ports_close_and_full_thermal_shower_reaches_target(self):
        wn, original, props = hierarchical_case(stagnant=True)
        inputs, tmv, target, _ = isolate_outlet(original, wn, "S1")
        tracker = TapArrival("S1", target, tolerance_C=0.5, pressure_requirement_m=10, tmv=tmv)
        run = run_coupled(
            wn,
            inputs,
            props,
            duration_s=20,
            time_step_s=1,
            thermal_options=ThermalOptions(
                integration_method="implicit",
                merge_adjacent_packages=True,
                axial_convection_mode="richardson",
            ),
            coupling_options=CouplingOptions(
                zero_fcv_mode="closed",
                tmv_fcv_control="single_regulated",
            ),
            minimum_fixture_pressure_m={"S1": 10},
            stop_when=tracker,
            note=None,
        )
        self.assertEqual(run.summary["status"], "PASS_COUPLED")
        self.assertTrue(tracker.result()["feasible_at_arrival"])
        self.assertLess(run.summary["duration_s"], 20)
        idle = run.tmvs.xs("TMV_B1", level="name")
        self.assertTrue((idle.hot_status == "CLOSED").all())
        self.assertTrue((idle.cold_status == "CLOSED").all())
        self.assertLess(idle.hot_actual_m3_s.abs().max(), 2e-8)
        self.assertLess(idle.cold_actual_m3_s.abs().max(), 2e-8)
        self.assertLess(run.summary["maximum_node_flow_imbalance_m3_s"], 2e-8)

    def test_positive_request_reopens_ports_after_zero_flow_periods(self):
        wn, inputs, props = hierarchical_case()
        patterns = pd.DataFrame(
            {"B1": [0] * 5, "S1": [0, 0.0001, 0.0001, 0, 0.0001], "T1": [0] * 5},
            index=[0, 1, 2, 3, 4],
        )
        inputs.patterns = patterns
        with patch("thapps.coupled.advance_thermal_interval", wraps=advance_thermal_interval) as intervals:
            run = run_coupled(
                wn,
                inputs,
                props,
                duration_s=4,
                time_step_s=1,
                thermal_options=NO_HEAT,
                coupling_options=CouplingOptions(zero_fcv_mode="closed"),
                note=None,
            )
        # The terminal hydraulic sample starts no further thermal interval.
        for inlet, column in (("VH_TMV_LOCAL", "hot_status"), ("VC_TMV_LOCAL", "cold_status")):
            self.assertEqual(
                [call.kwargs["link_status"][inlet] for call in intervals.call_args_list],
                [run.tmvs.loc[(t, "TMV_LOCAL"), column] for t in range(4)],
            )
        for t in (0, 3):
            local = run.tmvs.loc[(t, "TMV_LOCAL")]
            self.assertEqual(local.hot_status, "CLOSED")
            self.assertEqual(local.cold_status, "CLOSED")
        for t in (1, 2, 4):
            local = run.tmvs.loc[(t, "TMV_LOCAL")]
            self.assertNotEqual(local.hot_status, "CLOSED")
            self.assertNotEqual(local.cold_status, "CLOSED")
            self.assertAlmostEqual(
                local.hot_actual_m3_s + local.cold_actual_m3_s, 0.0001, delta=2e-8
            )

    def test_all_positive_mixing_matches_original_mode(self):
        options = dict(duration_s=2, time_step_s=1, thermal_options=NO_HEAT, note=None)
        legacy = run_coupled(
            *hierarchical_case(),
            **options,
            coupling_options=CouplingOptions(zero_fcv_mode="active"),
        )
        closed = run_coupled(
            *hierarchical_case(),
            **options,
            coupling_options=CouplingOptions(zero_fcv_mode="closed"),
        )
        for kind in ("node", "link"):
            for key in getattr(legacy.results, kind):
                pd.testing.assert_frame_equal(
                    getattr(legacy.results, kind)[key],
                    getattr(closed.results, kind)[key],
                )
        self.assertEqual(legacy.temperatures, closed.temperatures)

    def test_native_failure_captures_working_inp_and_report_before_cleanup(self):
        wn, inputs, _ = _dummy_case("S1")
        schedule = sample_patterns(inputs.patterns, 1, 0, note=None)
        with HydraulicStepper(wn, schedule, detailed_status=True) as step:
            actual = step._api.ENrunH

            def warning():
                time = actual()
                step._api.errcode = 2
                return time

            with patch.object(step._api, "ENrunH", side_effect=warning):
                with self.assertRaises(HydraulicConvergenceError) as caught:
                    step.solve()
            error = caught.exception
            self.assertEqual(error.native_code, 2)
            self.assertEqual(error.time_s, 0)
            self.assertIn("[PIPES]", error.inp_text.upper())
            self.assertIn("P1", error.inp_text)
            self.assertIn("Darcy-Weisbach", error.report_text)
            self.assertIn("iterations", error.diagnostics)

    def test_export_saves_native_diagnostics_on_failure(self):
        error = HydraulicConvergenceError(
            0, 2, {"iterations": 201}, "native report", "working input"
        )
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "B1"
            files = save_hydraulic_failure(error, folder)
            self.assertEqual(len(files), 3)
            self.assertEqual((folder / "hydraulic_failure.rpt").read_text(), "native report")
            self.assertIn("native code 2", str(error))

    def test_mode_is_explicit_and_invalid_modes_are_rejected(self):
        self.assertEqual(CouplingOptions().zero_fcv_mode, "active")
        with self.assertRaisesRegex(ValueError, "zero_fcv_mode"):
            CouplingOptions(zero_fcv_mode="unknown")


if __name__ == "__main__":
    unittest.main()
