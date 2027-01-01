"""Exercise the school entry point without running a five-day simulation in the test suite."""

from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from examples.school import run
from thapps.coupled import CoupledModel, CouplingOptions
from thapps.temperature import AXIAL_CONVECTION_FACTOR, ThermalOptions
from thapps.results import run_log


class SchoolExampleTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.args = ["--output-dir", str(self.root)]
        self.console = StringIO()

    def test_default_loads_the_three_model_files_and_runs_once(self):
        with patch.object(run, "load_model", wraps=run.load_model) as load, \
                patch.object(CoupledModel, "run", autospec=True) as simulate, \
                patch("thapps.results.shutil.disk_usage", return_value=SimpleNamespace(free=60 * 2**30)), \
                redirect_stdout(self.console):
            def save(model, **options):
                folder = options["output_dir"]
                (folder / "supporting_data").mkdir(parents=True)
                options["note"](f"Results · {folder}")
                return SimpleNamespace(dashboard_error=None, dashboard_opener="S0.viewer.pyz")
            simulate.side_effect = save
            run.main(self.args)
        load.assert_called_once()
        self.assertEqual([p.name for p in load.call_args.args],
                         ["network.inp", "network_properties.xlsx", "physical_properties.xlsx"])
        simulate.assert_called_once()
        opts = simulate.call_args.kwargs
        self.assertEqual((opts["duration_s"], opts["time_step_s"]), (432000, 1))
        self.assertTrue(opts["dashboard"])
        self.assertEqual(opts["metadata"]["clock_start"], "Thursday 06:00")
        self.assertEqual(opts["metadata"]["case"], "S0")
        self.assertEqual(len(opts["heater_boundaries"]), 7)
        self.assertEqual(opts["output_dir"].name, "S0")
        self.assertEqual(opts["output_dir"].parent.parent, self.root.resolve())
        self.assertEqual(opts["plan_units_per_metre"], 100)
        self.assertNotIn("thermal_options", opts)
        self.assertNotIn("factor", opts)
        self.assertEqual(AXIAL_CONVECTION_FACTOR, 0.00025)
        model = simulate.call_args.args[0]
        thermal = ThermalOptions.for_network(model.network, model.inputs, opts["plan_units_per_metre"])
        self.assertEqual(thermal, ThermalOptions.standard(100))
        control = CouplingOptions.for_network(model.network, model.inputs)
        self.assertEqual(control.circulation_mode, "demand_compensated")
        self.assertEqual(opts["coupling_options"], control)
        self.assertEqual(control.tmv_demand_substeps, 5)
        self.assertEqual(control.tmv_fcv_control, "single_regulated")
        self.assertEqual(control.hydraulic_failure_recovery, "cold_restart_once")
        self.assertEqual(opts["indicator_options"]["wall_cardinal_C"], [9.7, 38.5, 48.3])
        self.assertEqual(opts["indicator_options"]["bulk_cardinal_C"], [9.7, 38.5, 48.3])
        self.assertIsNone(load.call_args.kwargs["source_temperature_C"])
        self.assertNotIn("minimum_fixture_pressure_m", opts)
        self.assertNotIn("velocity_limits_m_s", opts)
        self.assertEqual([p for p in self.root.rglob("*") if p.is_file()],
                         [opts["output_dir"] / "supporting_data" / "progress.log"])

    def test_short_config_uses_standard_defaults(self):
        from inspect import signature
        from thapps.indicators import default_surface_settings
        project = SimpleNamespace(__file__=run.config.__file__, DURATION_S=1800)
        with patch.object(run, "config", project), patch.object(CoupledModel, "run", autospec=True) as simulate, \
                redirect_stdout(self.console):
            simulate.return_value = SimpleNamespace(dashboard_error=None, dashboard_opener="Baseline.viewer.pyz")
            run.main(self.args)
        model = simulate.call_args.args[0]
        opts = simulate.call_args.kwargs
        self.assertEqual(opts["time_step_s"], signature(CoupledModel.run).parameters["time_step_s"].default)
        self.assertEqual(opts["duration_s"], 1800)
        self.assertEqual(opts["plan_units_per_metre"], 1)
        self.assertEqual(opts["label"], "network")
        self.assertEqual(opts["metadata"], {"case": "Baseline", "clock_start": None})
        self.assertEqual(opts["indicator_options"], default_surface_settings())
        self.assertEqual(opts["coupling_options"], CouplingOptions.for_network(model.network, model.inputs))
        self.assertEqual(opts["coupling_options"].circulation_mode, "demand_compensated")
        self.assertIsNone(opts["heater_boundaries"])
        self.assertTrue(opts["dashboard"])

    def test_missing_duration_and_misspelt_overrides_are_caught(self):
        for values, key in (({}, "DURATION_S"), (dict(DURATION_S=60, TIME_STP_S=1), "TIME_STP_S")):
            with self.subTest(key=key), patch.object(run, "config", SimpleNamespace(**values)), \
                    patch.object(run, "load_model") as load, redirect_stderr(StringIO()) as err:
                with self.assertRaises(SystemExit):
                    run.main(self.args + ["--validate"])
                self.assertIn(key, err.getvalue())
                load.assert_not_called()

    def test_python_keywords_keep_the_standard_solver(self):
        from dataclasses import replace
        from thapps.indicators import default_surface_settings
        from tests.support.coupled_tmvs import circulation_case
        network, inputs, properties = circulation_case()
        model = CoupledModel(network, inputs, properties, 7, {}, {})
        standard = CouplingOptions.for_network(network, inputs)
        for mode in (None, "demand_compensated", "additive", "idle_only"):
            with self.subTest(mode=mode), patch("thapps.coupled.run_coupled") as solver:
                model.run(ctmi_cardinal_C=(10, 35, 45), **({"circulation_mode": mode} if mode else {}))
                opts = solver.call_args.kwargs
                self.assertEqual(opts["indicator_options"], default_surface_settings((10, 35, 45)))
                self.assertEqual(opts["coupling_options"], replace(standard, circulation_mode=mode or "demand_compensated"))

    def test_python_keywords_reject_conflicts_before_saving(self):
        from tests.support.coupled_tmvs import circulation_case
        network, inputs, properties = circulation_case()
        model = CoupledModel(network, inputs, properties, 7, {}, {})
        for opts in (dict(circulation_mode="mistyped"),
                     dict(circulation_mode="idle_only", coupling_options=CouplingOptions()),
                     dict(ctmi_cardinal_C=(10, 35, 45), indicator_options={})):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                model.run(output_dir=self.root / "never", **opts)
        self.assertFalse(list(self.root.iterdir()))

    def test_project_settings_control_the_case_label_and_duration(self):
        with patch.multiple(run.config, CASE="Demo", LABEL="Local network", DURATION_S=90,
                            HEATER_BOUNDARIES=None, CTMI_CARDINAL_C=(10, 35, 45)), \
                patch.object(run, "load_model") as load, redirect_stdout(self.console):
            model = load.return_value
            model.run.return_value = SimpleNamespace(dashboard_error=None, dashboard_opener="Demo.html")
            run.main(self.args)
        opts = model.run.call_args.kwargs
        self.assertEqual(opts["label"], "Local network")
        self.assertEqual(opts["metadata"]["case"], "Demo")
        self.assertEqual(opts["output_dir"].name, "Demo")
        self.assertIsNone(opts["heater_boundaries"])
        self.assertEqual(opts["duration_s"], 90)
        self.assertEqual(opts["indicator_options"]["wall_cardinal_C"], [10, 35, 45])
        self.assertEqual(opts["indicator_options"]["bulk_cardinal_C"], [10, 35, 45])

    def test_circulation_setting_only_changes_the_operating_rule(self):
        from dataclasses import replace
        from tests.support.coupled_tmvs import circulation_case
        network, inputs, _ = circulation_case()
        standard = CouplingOptions.for_network(network, inputs)
        for mode in ("demand_compensated", "additive", "idle_only"):
            with self.subTest(mode=mode), patch.multiple(run.config, CIRCULATION_MODE=mode,
                    HEATER_BOUNDARIES=None), patch.object(run, "load_model") as load, redirect_stdout(self.console):
                model = load.return_value
                model.network, model.inputs = network, inputs
                model.run.return_value = SimpleNamespace(dashboard_error=None, dashboard_opener="Example.html")
                run.main(self.args)
                self.assertEqual(model.run.call_args.kwargs["coupling_options"],
                                 replace(standard, circulation_mode=mode))

    def test_unassigned_pump_is_reported_before_output(self):
        from tests.support.coupled_tmvs import circulation_case
        network, inputs, _ = circulation_case()
        inputs.valves.at["TMV_CENTRAL", "supplies"] = ("TMV_LOCAL",)
        for mode in ("idle_only", "demand_compensated"):
            for args in ([], ["--validate"]):
                with self.subTest(mode=mode, args=args), patch.multiple(run.config, CIRCULATION_MODE=mode,
                        HEATER_BOUNDARIES=None), patch.object(run, "load_model") as load, redirect_stderr(StringIO()) as err:
                    model = load.return_value
                    model.network, model.inputs = network, inputs
                    with self.assertRaises(SystemExit):
                        run.main(self.args + args)
                    model.run.assert_not_called()
                    self.assertIn("P_CIRC", err.getvalue())
                    self.assertIn("additive", err.getvalue())
                    self.assertIn("Valves.supplies", err.getvalue())
        self.assertFalse(list(self.root.iterdir()))
        self.assertEqual(CouplingOptions.for_network(network, inputs, circulation_mode="additive").circulation_mode,
                         "additive")

    def test_validation_makes_no_output(self):
        with patch.object(CoupledModel, "run") as simulate, redirect_stdout(self.console):
            run.main(self.args + ["--validate"])
        simulate.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))

    def test_custom_project_and_short_final_interval(self):
        with patch.multiple(run.config, PROJECT="WestWing", RESULTS_ROOT=self.root,
                            CASE="Trial", TIME_STEP_S=5), redirect_stdout(self.console):
            run.main(["--validate", "--duration", "12"])
        text = self.console.getvalue()
        self.assertIn("920 links | 4 saved reports planned | 5 s step", text)
        self.assertIn("Circulation · demand_compensated | P_CIRC", text)
        self.assertIn("Reservoir temperature · 6 °C (Pipes, common source_T)", text)
        self.assertIn("Hot-water system flows and volumes · 7 measurement rows", text)
        self.assertIn(str(self.root.resolve() / "WestWing"), text)
        self.assertFalse(list(self.root.iterdir()))

    def test_reservoir_default_does_not_change_boundary_or_enable_flow_table(self):
        with patch.multiple(run.config, SOURCE_TEMPERATURE_C=8, HEATER_BOUNDARIES=None), \
                patch.object(CoupledModel, "run", autospec=True) as solve, redirect_stdout(self.console):
            run.main(self.args + ["--validate"])
            solve.assert_not_called()
            text = self.console.getvalue()
            self.assertIn("Reservoir temperature · 8 °C (config.py)", text)
            self.assertIn("no measurement links defined", text)
            solve.return_value = SimpleNamespace(dashboard_error=None, dashboard_opener="viewer.pyz")
            run.main(self.args + ["--duration", "1"])
            model = solve.call_args.args[0]
            self.assertEqual(model.source_temperature_C, 8)
            sources = model.inputs.pipes.query('element_type == "boundary"')
            self.assertEqual(sources.source_T_C.tolist(), [6.])
            self.assertIsNone(solve.call_args.kwargs["heater_boundaries"])

    def test_flow_table_validation_lists_actual_inp_endpoints(self):
        with patch.object(CoupledModel, "run") as simulate, redirect_stdout(self.console):
            run.main(self.args + ["--validate"])
        simulate.assert_not_called()
        report = self.console.getvalue()
        self.assertIn("7 measurement rows", report)
        self.assertIn("fresh · HWH_1__inlet · HP_S0_N001 -> HWH_1_bottom", report)
        self.assertIn("outlet · HWH_3__outlet · HWH_3_top -> HP_S0_N012", report)
        for value in run.config.HEATER_BOUNDARIES.values():
            self.assertIsInstance(value, str)
            self.assertIn(" · " + value + " · ", report)
        self.assertFalse(list(self.root.iterdir()))

    def test_incomplete_table_fails_before_creating_files(self):
        with patch.object(CoupledModel, "run") as simulate, \
                patch.object(run.config, "HEATER_BOUNDARIES", {"fresh": "HWH_1__inlet"}), \
                redirect_stderr(self.console), self.assertRaises(SystemExit):
            run.main(self.args)
        simulate.assert_not_called()
        self.assertIn("Missing required measurement: outlet", self.console.getvalue())
        self.assertFalse(list(self.root.iterdir()))

    def test_copied_boundary_ids_fail_before_simulating(self):
        with patch.object(CoupledModel, "run") as simulate, \
                patch.object(run.config, "HEATER_BOUNDARIES", {"fresh": "WrongID", "outlet": "HWH_3__outlet"}), \
                redirect_stderr(self.console):
            for extra in ([], ["--validate"]):
                with self.subTest(extra=extra), self.assertRaises(SystemExit):
                    run.main(self.args + extra)
        simulate.assert_not_called()
        self.assertIn("WrongID", self.console.getvalue())
        self.assertIn("HEATER_BOUNDARIES = None", self.console.getvalue())
        self.assertFalse(list(self.root.iterdir()))

    def test_invalid_settings_are_identified_before_loading(self):
        for key, value in (("CASE", "../old"), ("PROJECT", "A/B"), ("CASE", "nul"),
                           ("LABEL", ""), ("TIME_STEP_S", 0), ("DURATION_S", 1.5),
                           ("CIRCULATION_MODE", "unknown"), ("CIRCULATION_MODE", None),
                           ("PLAN_UNITS_PER_METRE", -1), ("CTMI_CARDINAL_C", (10, 20, 40)),
                           ("CTMI_CARDINAL_C", (9, False, 45)), ("CTMI_CARDINAL_C", (9, 36)),
                           ("CLOCK_START", "25:00"), ("FREE_SPACE_RESERVE_GIB", -1)):
            with self.subTest(key=key), patch.object(run.config, key, value), \
                    patch.object(run, "load_model") as load, redirect_stderr(StringIO()) as err:
                with self.assertRaises(SystemExit):
                    run.main(self.args + ["--validate"])
                load.assert_not_called()
                self.assertIn(key, err.getvalue())
        self.assertFalse(list(self.root.iterdir()))

    def test_invalid_options_never_start_a_run(self):
        with patch.object(run, "load_model") as load, redirect_stderr(self.console):
            for args in [["--duration", "0"], ["--duration", "432001"], ["--guided"]]:
                with self.subTest(args=args), self.assertRaises(SystemExit) as exc:
                    run.main(self.args + args)
                self.assertEqual(exc.exception.code, 2)
        load.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))

    def test_log_receives_report_counts_and_pauses_below_reserve(self):
        import pandas as pd
        inputs = SimpleNamespace(pipes=pd.DataFrame({"element_type": ["boundary", "pipe", "heater"]}))
        space = [SimpleNamespace(free=gib*2**30) for gib in [8, 10, 12, 15, 15]]
        path = self.root / "log"
        with patch("thapps.results.shutil.disk_usage", side_effect=space), \
                patch("thapps.results.time.sleep") as wait, redirect_stdout(self.console):
            with run_log(path, inputs, 12, reserve_gib=10) as (note, report):
                report({"time_s": 0, "water_package_count": 2})
                report({"time_s": 12, "water_package_count": 3})
                note("Done")
        wait.assert_called_once_with(30)
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text, self.console.getvalue())
        self.assertIn("PAUSED", text)
        self.assertIn("12/12 s (100.00%) | 3/2 parcels/links", text)
        with self.assertRaises(FileExistsError), run_log(path, inputs, 12):
            pass
