"""Exercise the saved-project interface, including the portable launchers."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import pandas as pd

from tests.test_inputs import fixture, raw
from thapps.coupled import load_model
from thapps.dashboard import _attach_pipe_properties
from thapps.dashboard import inspect_pair
from thapps.inputs import PATTERN_TIME_HEADER, VALVE_HEADERS
from thapps.results import read_plot_series, unpack_html


class TestProjectOutput(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(temp.name).resolve()
        network = root / "my_network.inp"
        network.write_text(
            "[JUNCTIONS]\nD 0 1\n[RESERVOIRS]\nR 30\n"
            "[PIPES]\nP R D 3 20 0.01 0 OPEN\n"
            "[COORDINATES]\nD 3 0\nR 0 0\n[OPTIONS]\nUNITS LPM\nHEADLOSS D-W\n[END]\n", encoding="ascii"
        )
        workbook = root / "network_properties.xlsx"
        tables = fixture()
        tables["Patterns"] = raw([PATTERN_TIME_HEADER, "D"], [[0, 3], [5, 0]])
        tables["Valves"] = raw(VALVE_HEADERS, [])
        with pd.ExcelWriter(workbook, engine="openpyxl") as writer:
            for sheet, frame in tables.items():
                frame.to_excel(writer, sheet_name=sheet, index=False, header=False)
        physical = root / "physical_properties.xlsx"
        constants = dict(
            w_rho=1000, w_cp=4180, w_k=0.6, w_mu=0.001, w_beta=0.0002,
            cu_rho=8900, cu_cp=385, cu_k=390,
            a_rho=1.2, a_cp=1000, a_k=0.026, a_mu=0.000018,
        )
        with pd.ExcelWriter(physical, engine="openpyxl") as writer:
            for name, value in constants.items():
                pd.DataFrame({"T": [0, 100], "value": [value, value]}).to_excel(
                    writer, sheet_name=name, index=False
                )

    def run_project(self, temperature=7, block=2, **paths):
        model = load_model(
            self.root / "my_network.inp", self.root / "network_properties.xlsx",
            self.root / "physical_properties.xlsx", source_temperature_C=temperature,
        )
        return model.run(
            duration_s=12, time_step_s=5, dashboard_block_reports=block, note=None,
            **(paths or {"results_dir": self.root / "results"}),
        )

    def verify(self, page, expected=True):
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(page.with_suffix(".viewer.pyz")), "--check"],
            text=True, capture_output=True,
        )
        self.assertEqual(result.returncode == 0, expected, result.stdout + result.stderr)
        if not expected:
            self.assertIn("Unable to open", result.stderr)

    def test_pipe_properties_and_archived_workbook(self):
        first = self.run_project()
        self.assertIsNone(first.dashboard_error)
        model, _ = unpack_html(first.dashboard_path)
        link = next(link for link in model["network"]["links"] if link["id"] == "P")
        self.assertEqual(link["diameter_mm"], 20)
        self.assertEqual(link["pipe_material"], "cu")
        self.assertEqual(link["insulation_mm"], 20)
        self.assertEqual(link["insulation_product"], "rock wool")
        saved = Path(first.storage_path) / "run_summary.json"
        metadata = json.loads(saved.read_bytes())["metadata"]
        properties = metadata.pop("dashboard_pipe_properties")
        old = [{"id": "P"}]
        _attach_pipe_properties(old, metadata)
        self.assertEqual(old, [{"id": "P"}])
        _attach_pipe_properties(old, metadata, self.root / "network_properties.xlsx")
        self.assertEqual(old[0], {"id": "P", **properties["P"]})
        with self.assertRaisesRegex(ValueError, "does not match"):
            _attach_pipe_properties(old, metadata, self.root / "physical_properties.xlsx")
        metadata["dashboard_pipe_properties"] = properties
        with self.assertRaisesRegex(ValueError, "property IDs"):
            _attach_pipe_properties([{"id": "Q"}], metadata)
        properties["P"]["insulation_mm"] = -1
        with self.assertRaisesRegex(ValueError, "construction"):
            _attach_pipe_properties(old, metadata)

    def test_project_contents_and_relative_shortcut(self):
        from thapps.results import data_directory, read_result_table
        from thapps.dashboard import project_opener
        base = self.root / "Area B & A 50%!"
        run = self.run_project(output_dir=base)
        self.assertIsNone(run.dashboard_error)
        page = run.dashboard_path
        shortcut = base / "Open Area B & A 50%! dashboard.cmd"
        self.assertEqual(set(base.iterdir()), {shortcut, base / "dashboard", base / "supporting_data"})
        self.assertEqual(run.storage_path, data_directory(base))
        self.assertEqual(page.parent, base / "dashboard")
        self.assertEqual(len(list(page.parent.iterdir())), 4)
        self.assertEqual(run.dashboard_opener, shortcut if os.name == "nt" else page.with_suffix(".viewer.pyz"))
        self.assertIn(r'"%~dp0dashboard\Open Area B & A 50%%!.cmd"', shortcut.read_text())
        self.assertNotIn(str(base), shortcut.read_text())
        with self.assertRaises(FileExistsError):
            project_opener(page)
        with self.assertRaises(FileExistsError):
            self.run_project(output_dir=base, on_exists="error")
        raw = run.storage_path
        record = json.loads((raw / "run_summary.json").read_bytes())
        pd.testing.assert_frame_equal(read_result_table(base, record, "Node Pressure (m)"),
                                      read_result_table(raw, record, "Node Pressure (m)"))
        moved = self.root / "Moved project"
        base.rename(moved)
        self.verify(moved / "dashboard" / page.name)
        self.assertTrue((moved / shortcut.name).is_file())

    def test_repeat_and_move(self):
        first = self.run_project()
        self.assertIsNone(first.dashboard_error)
        page = first.dashboard_path
        self.assertEqual(page.name, "my_network.html")
        self.assertTrue((page.parent / "Open my_network.cmd").is_file())
        self.verify(page)
        results = page.with_suffix(".thplots")
        series = read_plot_series(page, results, [("demand", "D")], start_s=10)
        self.assertEqual(len(series["demand", "D"]), 2)  # t=10 and the final partial interval at 12
        raw = (Path(first.storage_path) / "run_summary.json").read_bytes()
        other = self.run_project(temperature=10)
        self.assertEqual(Path(other.storage_path).parts[-2:], ("my_network_2", "supporting_data"))
        self.assertEqual((Path(first.storage_path) / "run_summary.json").read_bytes(), raw)
        self.verify(other.dashboard_path)
        self.verify(page)
        with self.assertRaises(FileExistsError):
            self.run_project(output_dir=first.storage_path, on_exists="error")
        second = other.dashboard_path.with_suffix(".thplots")
        with second.open("rb") as stream, self.assertRaises(ValueError):
            inspect_pair(page.read_bytes(), stream)
        moved = shutil.copytree(page.parent, self.root / "folder with spaces") / page.name
        self.verify(moved)
        data = moved.with_suffix(".thplots")
        data.unlink()
        self.verify(moved, False)
        shutil.copyfile(second, data)
        self.verify(moved, False)
        shutil.copyfile(other.dashboard_path, moved)
        self.verify(moved, False)

    def test_separate_indicator_path_cannot_replace_another_run(self):
        target = self.root / "other" / "indicators"
        target.mkdir(parents=True)
        before = target / "indicator_timeseries.csv"
        before.write_bytes(b"prior results")
        with self.assertRaisesRegex(ValueError, "indicator_options"):
            self.run_project(
                results_dir=self.root / "results", indicator_options={"output_dir": target}
            )
        self.assertEqual(before.read_bytes(), b"prior results")
        self.assertFalse((self.root / "results").exists())

    def test_readme_configuration_runs_outside_the_repository(self):
        """Exercise the documented runner and template with a one-pipe network."""
        root = Path(__file__).resolve().parents[1]
        project = self.root / "hospital"
        files = project / "inputs"
        files.mkdir(parents=True)
        shutil.copyfile(root / "examples/school/run.py", project / "run.py")
        guide = (root / "README.md").read_text(encoding="utf-8")
        block = guide.split('<a id="project-configuration"></a>', 1)[1]
        # The first example sets only the duration. This test edits all three file names.
        full = block.split("**Full template.**", 1)[1]
        template = full.split("```python\n", 1)[1].split("\n```", 1)[0]
        for original, default, chosen in (
            ("my_network.inp", "network.inp", "wing.inp"),
            ("network_properties.xlsx", "network_properties.xlsx", "building.xlsx"),
            ("physical_properties.xlsx", "physical_properties.xlsx", "materials.xlsx"),
        ):
            shutil.copyfile(self.root / original, files / chosen)
            template = template.replace(f'"{default}"', f'"{chosen}"')
        # This fixture has no boundary row. Supply the reservoir temperature explicitly.
        template = template.replace("SOURCE_TEMPERATURE_C = None", "SOURCE_TEMPERATURE_C = 7.0")
        (project / "config.py").write_text(template, encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, (str(root), os.environ.get("PYTHONPATH")))), PYTHONUTF8="1")

        def invoke(*args):
            proc = subprocess.run([sys.executable, "-B", "run.py", *args], cwd=project,
                                  env=env, capture_output=True, encoding="utf-8", timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout

        self.assertIn("86,401 saved reports planned", invoke("--validate"))
        self.assertFalse((project / "results").exists())
        self.assertIn("Open dashboard", invoke("--duration", "12"))
        case, = (project / "results/hospital").glob("*/Baseline")
        self.assertEqual({f.name for f in case.iterdir()},
                         {"Open Baseline dashboard.cmd", "dashboard", "supporting_data"})
        view, _ = unpack_html(case / "dashboard/Baseline.html")
        self.assertEqual(view["network"]["label"], "Baseline · Hospital building")
        self.assertEqual(view["clockStart"], "06:00")
        self.assertEqual(view["network"]["heaterBoundaries"], [])
        record = json.loads((case / "supporting_data/run_summary.json").read_bytes())
        self.assertEqual(record["summary"]["report_frames"], 13)
        self.assertEqual(record["metadata"]["input_files"]["inp"]["path"], "inputs/wing.inp")
        self.assertEqual(record["metadata"]["source_temperature_C"], 7.0)

    def test_header_and_output_names(self):
        from thapps.dashboard import open_dashboard
        from unittest.mock import patch
        for folder, label, expected, name in (
            (None, "network", "my_network", "my_network"),
            (None, "network", "my_network_2 · my_network", "my_network_2"),
            ("West", "Weekday", "West · Weekday", "West"),
            ("run", "network", "my_network", "my_network"),
        ):
            with self.subTest(expected=expected):
                paths = {"output_dir": self.root / folder} if folder else {"results_dir": self.root / "runs"}
                run = self.run_project(label=label, **paths)
                self.assertIsNone(run.dashboard_error)
                self.assertEqual(run.dashboard_path.stem, name)
                self.assertEqual(unpack_html(run.dashboard_path)[0]["network"]["label"], expected)
                with patch("thapps.dashboard.launch") as serve:
                    open_dashboard(run.dashboard_path)
                    serve.assert_called_once()
                    self.assertEqual(serve.call_args.args[1], run.dashboard_path.with_suffix(".thplots"))

    def test_embedded(self):
        result = self.run_project(block=360, output_dir=self.root / "run_2")
        self.assertIsNone(result.dashboard_error)
        shortcut = self.root / "run_2" / "Open run_2 dashboard.cmd"
        self.assertIn(r'start "" "%~dp0dashboard\run_2.html"', shortcut.read_text())
        self.assertEqual(shortcut if os.name == "nt" else result.dashboard_path, result.dashboard_opener)
        self.assertEqual(result.dashboard_path.name, "run_2.html")
        self.assertEqual(list(result.dashboard_path.parent.iterdir()), [result.dashboard_path])

    def test_wall_history_with_surface_indicators(self):
        import numpy as np
        from thapps.temperature import ThermalOptions
        from thapps.indicators import default_surface_settings
        run = self.run_project(
            temperature=60, block=2, output_dir=self.root / "wall",
            thermal_options=ThermalOptions(integration_method="implicit", separate_pipe_wall=True),
            indicator_options=default_surface_settings(), chunk_frames=2,
        )
        self.assertIsNone(run.dashboard_error)
        m, _ = unpack_html(run.dashboard_path)
        keys = ["inner", "nowTWPE", "nowLR"]
        window = run.read_window(0, 12)
        traces = read_plot_series(run.dashboard_path, run.dashboard_path.with_suffix(".thplots"),
                                  [(k, "P") for k in keys])
        pipe = m["network"]["links"][0]
        for key in keys:
            self.assertIn(key, m["descriptors"])
            values = traces[key, "P"]
            np.testing.assert_allclose(values, [s["P"] for s in window.temperatures[key]])
            self.assertEqual(len(values), 4)  # Includes the short last interval.
            if key == "inner":
                self.assertAlmostEqual(max(values), pipe["values"]["peakInner"])
                self.assertEqual(pipe["times"]["peakInner"], [0, 5, 10, 12][np.argmax(values)])
            else:
                self.assertEqual(values[0], 0)
                self.assertTrue(np.all(np.diff(values) >= 0))
                field = "wall" if key == "nowTWPE" else "fixedTreatment"
                self.assertAlmostEqual(values[-1], pipe["values"][field])
        self.assertGreater(traces["nowTWPE", "P"][-1], 0)
        # The scale uses each report's own time, including the final 2 s step.
        daily = np.asarray(traces["nowLR", "P"][1:]) * 86400 / [5, 10, 12]
        np.testing.assert_allclose(m["scales"]["dailyTLRP"], [0., daily.max()])
        self.verify(run.dashboard_path)

    def test_display_limit_is_outside_indicator_settings(self):
        from thapps.indicators import default_surface_settings, validate_settings

        options = default_surface_settings()
        self.assertNotIn("hot_tlrp_limit_log10_per_day", options)
        options.update(domains={"P": "hot_water_distribution"}, surface_bins_per_C=0)
        validate_settings(options, ["P"])
        options["hot_tlrp_limit_log10_per_day"] = 4
        with self.assertRaisesRegex(ValueError, "Unknown indicator settings"):
            validate_settings(options, ["P"])

    def test_ordinary_exports_never_enable_an_example_from_the_case_name(self):
        # Both storage modes include the same built-in help.
        for block in (2, 360):
            with self.subTest(block=block):
                run = self.run_project(
                    block=block, output_dir=self.root / str(block) / "S0" / "run",
                    label="School example", metadata={"case": "S0"},
                )
                self.assertIsNone(run.dashboard_error)
                page = run.dashboard_path.read_text(encoding="utf-8")
                m, _ = unpack_html(run.dashboard_path)
                self.assertEqual(m["history"] is None, block == 360)
                self.assertEqual(run.dashboard_path.name, "S0.html")
                self.assertEqual(m["network"]["label"], "S0 · School example")
                for marker in ('id="guideBtn"', 'id="classificationGuide"', 'id="precisionIntro"',
                               'id="guideTitle"', 'id="exposureTools"', 'id="networkEnergy"'):
                    self.assertIn(marker, page)
                for marker in ('id="s0Walk"', 'schoolTour(', 'S0 guide', 's0guide',
                               'id="s0HourCheck"', 'id="s0EnergyCheck"', 'id="s0DecisionWhy"',
                               'example-03', 's0-01b-step-', 'Group 3D', 'B12 details'):
                    self.assertNotIn(marker, page)

    def test_default_surface_records_in_both_exports(self):
        for block in (2, 360):
            run = self.run_project(block=block, output_dir=self.root / f"default_{block}")
            self.assertIsNone(run.dashboard_error)
            m, _ = unpack_html(run.dashboard_path)
            self.assertTrue({"inner", "nowTWPE", "nowLR"} <= m["descriptors"].keys())
            self.assertEqual(m["history"] is None, block == 360)
            self.assertNotIn("limit", m["surface"])
            self.assertFalse({"daily_limit", "screened_id", "TWPE_hot_screened"}
                             & m["network"]["headline"].keys())
            out = Path(run.storage_path)
            folder = out / "indicators"
            for f in (out / "run_summary.json", folder / "indicator_summary.json",
                      folder / "indicator_timeseries.csv", folder / "indicator_pipe_map.csv"):
                text = f.read_text(encoding="utf-8-sig")
                for key in ("hot_tlrp_limit_log10_per_day", "TWPE_hot_screened",
                            "headline_indicator_keys", "radar set"):
                    self.assertNotIn(key, text, f.name)
            for name in ("indicator_summary.json", "indicator_timeseries.csv"):
                self.assertIn("TWPE_hot_max_s", (folder / name).read_text(encoding="utf-8-sig"))
            radial = pd.read_csv(Path(run.storage_path) / "radial_energy.csv", index_col="ID")
            row = radial.loc["P"]
            self.assertAlmostEqual(row.Q_in_J + row.Q_out_J, row.Q_gross_J)
            self.assertAlmostEqual(row.Q_out_kWh_per_m, m["network"]["links"][0]["values"]["heatOut"])
            self.assertAlmostEqual(row.peak_gross_W_per_m, m["network"]["links"][0]["values"]["heatPeakGross"])

    def test_no_silent_loss_of_saved_histories(self):
        from thapps.temperature import ThermalOptions
        for options, pattern in [
            (dict(record_wall_history=False), "automatic"),
            (dict(thermal_options=ThermalOptions()), "separate_pipe_wall"),
            (dict(indicator_options={"enabled": False}), "surface indicators"),
            (dict(indicator_options={"fixed_location_temperature": "link_bulk"}), "inner_surface"),
        ]:
            target = self.root / "bad"
            with self.assertRaisesRegex(ValueError, pattern):
                self.run_project(output_dir=target, **options)
            self.assertFalse(target.exists())

    def test_automatic_radial_even_without_rendering(self):
        run = self.run_project(output_dir=self.root / "data", dashboard=False, chunk_frames=2)
        self.assertEqual(run.storage_path, self.root / "data")
        self.assertFalse((run.storage_path / "supporting_data").exists())
        self.assertFalse(list(run.storage_path.glob("*.cmd")))
        self.assertTrue((Path(run.storage_path) / "radial_energy.csv").is_file())
        self.assertEqual(run.summary["wall_history"], ["inner", "nowTWPE", "nowLR"])
        self.assertTrue(set(run.summary["wall_history"]) <= run.read_window(0,12).temperatures.keys())

    def test_identical_power_and_energy_share_only_identical_payloads(self):
        from thapps.results import write_csv_tables
        for i, x in enumerate([2., 4., -0.0]):
            a = pd.DataFrame({"P": [0., 2.]})
            b = pd.DataFrame({"P": [-0.0 if i==2 else 0., x if i!=2 else 2.]})
            data = {"Radial Heat Flowrate (W)": a, "Radial Heat Transferred (J)": b}
            out = self.root / str(i)
            manifest = write_csv_tables(data, out, schema_directory=self.root / "schemas")
            vals = json.loads(manifest.read_bytes())["tables"]
            self.assertEqual(len({t["file"] for t in vals.values()}), 1 if i==0 else 2)
            for k, v in data.items():
                self.assertTrue((out / vals[k]["file"]).is_file())
                self.assertTrue(pd.read_csv(out / vals[k]["file"], index_col=0).equals(v))
