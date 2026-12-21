"""Offline exporter accepts non-school IDs, checks units/provenance and keeps diagnostics."""

import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from thapps.dashboard import Case, _inp_geometry, export


class DashboardChecks(unittest.TestCase):
    def fixture(self, root, us=False):
        inp = root / "arbitrary.inp"
        inp.write_text(
            "[JUNCTIONS]\na 0\nb 0\n[PIPES]\nodd a b "
            + ("3.280839895013123 0.78740157480315" if us else "1 20")
            + " 0 0 OPEN\n[OPTIONS]\nUNITS "
            + ("GPM" if us else "LPS")
            + "\n[COORDINATES]\na 0 0\nb 1 0\n[END]\n"
        )
        run = root / "run"
        (run / "indicators").mkdir(parents=True)
        meta = {
            "complete": True,
            "fixture_ids": ["b"],
            "input_files": {"inp": {"sha256": hashlib.sha256(inp.read_bytes()).hexdigest()}},
        }
        (run / "run_summary.json").write_text(json.dumps({"metadata": meta}))
        summary = {
            "complete": True,
            "duration_s": 2,
            "parameters": {
                "wall_cardinal_C": [15, 38.5, 45],
                "bulk_cardinal_C": [15, 38.5, 45],
                "inactivation": {},
            },
        }
        (run / "indicators/indicator_summary.json").write_text(json.dumps(summary))
        row = {
            "ID": "odd",
            "domain": "cold_water_distribution",
            "length_m": 1,
            "internal_diameter_m": 0.02,
            "thermal_kind": "pipe",
            "TWPE_s": 2,
            "T_CW_max_C": 60,
            "Delta_T_CW_max_K": 54,
            "T_CW_max_time_s": 1,
            "TLRP_location_log10": 0.04,
            "TLRP_location_first_max_time_s": 1,
        }
        for ref in ["D", "src"]:
            row.update(
                {
                    ref + "_peak_time_s": 2,
                    ref + "_peak_TWBE_D_s": 4,
                    ref + "_peak_TWBE_src_s": 5,
                    ref + "_peak_TWBE_D_min_at_peak_s": 1,
                    ref + "_peak_TWBE_src_min_at_peak_s": 2,
                    ref + "_peak_TLRP_D_log10": 0.2,
                    ref + "_peak_TLRP_full_log10": 0.3,
                }
            )
        with (run / "indicators/indicator_pipe_map.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, list(row))
            w.writeheader()
            w.writerow(row)
        return Case("Example <1>", run, inp)

    def test_arbitrary_network_offline_html_and_fixed_link_metric(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            case = self.fixture(root)
            page = export([case], root / "view.html").read_text(encoding="utf-8")
            self.assertIn("Example &lt;1&gt;", page)
            self.assertIn("Fixed-link TLRP", page)
            self.assertIn("case0", page)
            self.assertNotIn("Inspect S2", page)
            self.assertNotIn("cdn.plot.ly", page[:1000])
            self.assertNotIn("/*MAP_DATA*/", page)
            self.assertIn('"paired_minimum_at_peak": {"bulkD": 1.0', page)
            self.assertIn('"role": "demand"', page)

    def test_changed_geometry_is_rejected_without_altering_input(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            case = self.fixture(root)
            case.inp.write_text(case.inp.read_text() + "\n;changed")
            with self.assertRaisesRegex(ValueError, "INP does not match"):
                export([case], root / "view.html")

    def test_radial_layers_report_distinct_times_and_units(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            case = self.fixture(root)
            case.radial = True
            # Gain ends at the first report. The loss layer has real zeros.
            records = pd.DataFrame(
                [
                    dict(
                        Q_gross_kWh_per_m=1e-6,
                        Q_in_kWh_per_m=1e-6,
                        Q_out_kWh_per_m=0,
                        peak_gain_W_per_m=3.6,
                        peak_loss_W_per_m=0,
                        peak_gross_W_per_m=3.6,
                        Q_gross_last_exchange_s=1,
                        Q_in_last_gain_s=1,
                        Q_out_last_loss_s=None,
                        peak_gain_time_s=1,
                        peak_loss_time_s=None,
                        peak_gross_time_s=1,
                    )
                ],
                index=["odd"],
            )
            with patch("thapps.heat_loss.reduce_radial", return_value=records):
                page = export([case], root / "view.html").read_text(encoding="utf-8")
            payload, _ = json.JSONDecoder().raw_decode(page.split("const DATA=", 1)[1])
            link = payload["cases"]["case0"]["links"][0]
            for key in ("heatIn", "heatGross", "heatPeakIn", "heatPeakGross"):
                self.assertEqual(link["times"][key], 1)
            for key in ("heatOut", "heatPeakOut"):
                self.assertIsNone(link["times"][key])
                self.assertEqual(link["values"][key], 0)
            self.assertEqual(payload["metrics"]["heatIn"]["unit"], "kWh/m")
            self.assertEqual(payload["metrics"]["heatPeakGross"]["unit"], "W/m")

    def test_us_pipe_units_are_converted_independently_of_map_coordinates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            case = self.fixture(root, us=True)
            link = _inp_geometry(case.inp).get_link("odd")
            self.assertAlmostEqual(link.length, 1)
            self.assertAlmostEqual(link.diameter, 0.02)
            export([case], root / "view.html")


class ReportFigures(unittest.TestCase):
    """Compare plotted quantities with physical reports in SI units."""

    def setUp(self):
        from types import SimpleNamespace

        from thapps.temperature import get_network_data

        from tests.support.two_pipe_fixture import build_network

        wn = build_network(demand=0)
        wn.get_link("P1").thermal_kind = "boundary"
        wn.get_link("P2").vertices = [(1, 1)]
        self.data = get_network_data(wn)
        times = [2, 5, 7]

        def frame(**columns):
            return pd.DataFrame(columns, index=times, dtype=float)

        self.result = {
            "legend": "Test",
            "fixture_ids": ["D"],
            "results": SimpleNamespace(
                node={
                    "demand": frame(R=[0, -0.0001, 0], J=0, D=[0, 0.0001, 0]),
                    "pressure": frame(R=0, J=14, D=[13, 9, 15]),
                },
                link={"flowrate": frame(P1=[0, 0.0001, 0], P2=[0, 0.0001, -0.0001])},
            ),
            "temperatures": {
                "nodes": [dict(R=6, J=8, D=t) for t in (21, 27, 20)],
                "links": [dict(P1=6, P2=6) for _ in times],
            },
        }
        self.options = dict(
            elem_to_plot_2="Node", obj_to_plot_2="D", sim_to_plot_1="Test", sim_to_plot_2=["Test"]
        )

    def plot(self, time=6, **kwargs):
        from thapps.dashboard import draw_network_fig

        return draw_network_fig(self.data, [self.result], time, {**self.options, **kwargs}, 3)

    def test_short_final_step_window_and_workbook_only_fixture(self):
        network, line = self.plot(var_to_plot_1="Pressure", var_to_plot_2="Demand")
        self.assertIn("t = 5 s", network.layout.title.text)
        self.assertEqual(list(network.data[-2].x), ["D"])
        self.assertEqual(list(network.data[-2].y), [9])
        self.assertEqual(list(network.data[-1].y), [15])
        self.assertIn("t = 7 s", network.data[-1].text[0])
        self.assertEqual(list(line.data[0].x), [2, 5, 7])
        self.assertEqual(list(line.data[0].y), [0, 6, 0])
        _, series = self.plot(7, elem_to_plot_2="Link", obj_to_plot_2="P2", var_to_plot_2="Flow")
        self.assertEqual(list(series.data[0].y), [0, 6, -6])

    def test_geometry_retains_bend_and_equal_colours_do_not_join(self):
        fig, _ = self.plot()
        self.assertEqual(list(fig.data[0].x), [0, 0, None, 0, 1, 2, None])
        self.assertFalse(fig.data[0].connectgaps)
        self.assertEqual(fig.data[0].z[0], 0)
        self.assertIn("Link P1", fig.data[0].text[0])
        self.assertIn("Link P2", fig.data[0].text[4])
        self.assertIn("Base head = 3", fig.data[1].text[0])
        self.assertEqual(len(fig.layout.scene.annotations), 2)

    def test_empty_duplicate_and_misaligned_reports(self):
        from thapps.dashboard import _check_report_times

        for times in ([], [1, 1], [3, 1], [1, float("inf")]):
            with self.subTest(times=times), self.assertRaises(ValueError):
                _check_report_times(pd.Index(times))
        for request in (1, 8):
            with self.assertRaisesRegex(ValueError, "outside"):
                self.plot(request)
        for table in (
            self.result["results"].node["pressure"],
            self.result["results"].link["flowrate"],
        ):
            table.index = [2, 4, 7]
            with self.assertRaisesRegex(ValueError, "same report times"):
                self.plot()
            table.index = [2, 5, 7]
        self.result["temperatures"]["links"].pop()
        with self.assertRaisesRegex(ValueError, "matching report frames"):
            self.plot()

    def test_snapshot_has_visible_marker(self):
        for group in (self.result["results"].node, self.result["results"].link):
            for key in group:
                group[key] = group[key].iloc[:1]
        for values in self.result["temperatures"].values():
            del values[1:]
        _, line = self.plot(2)
        self.assertEqual(line.data[0].mode, "markers")
        self.assertEqual(list(line.data[0].y), [21])

    def test_active_pressure_requirement_and_missing_limit(self):
        from thapps.dashboard import fixture_pressure_table

        row = fixture_pressure_table(
            {"D": 10}, {"D": 1.0e-7}, {"D": 12}, zero_flow_tolerance_m3_s=1.0e-7
        ).loc["D"]
        self.assertEqual(row.status, "INACTIVE")
        for limit, status in [(None, "UNASSESSED"), (10, "PASS"), (11, "LOW")]:
            row = fixture_pressure_table({"D": 10}, {"D": 1.0e-7}, {"D": limit}).loc["D"]
            self.assertEqual(row.status, status)
        self.assertAlmostEqual(row.pressure_deficit_kPa, 9.80665)

    def test_different_cases_must_have_distinct_labels(self):
        from thapps.dashboard import create_dashboard_app

        with self.assertRaisesRegex(ValueError, "unique"):
            create_dashboard_app(
                data=self.data, results_dic=[self.result, self.result], duration=7, time_step=3
            )


class MapChecks(unittest.TestCase):
    def test_screen_is_strict_and_separate_from_the_full_hot_maximum(self):
        from thapps.dashboard import _map_headline

        def hot(id, wall, tlrp):
            return dict(
                id=id,
                domain="hot_water_distribution",
                values=dict(wall=wall, bulkD=0.5, fixedTreatment=tlrp),
            )

        summary = {"duration_s": 432000, "parameters": {"hot_tlrp_limit_log10_per_day": 4}}
        links = [hot("a", 50, 20), hot("b", 25, 19.99)]
        h = _map_headline(links, summary)
        self.assertEqual(h["TWPE_hot"], 50)
        self.assertEqual(h["TWPE_hot_screened"], 25)
        self.assertEqual(h["screened_id"], "b")
        self.assertIsNone(_map_headline(links[:1], summary)["TWPE_hot_screened"])
        summary["TWPE_hot_screened_max_s"] = 50 * 3600
        with self.assertRaisesRegex(ValueError, "disagree"):
            _map_headline(links, summary)

    def test_checks_saved_duration_and_temperature_time_is_paired(self):
        from thapps.dashboard import load_case

        with tempfile.TemporaryDirectory() as folder:
            case = DashboardChecks().fixture(Path(folder))
            path = case.run / "run_summary.json"
            r = json.loads(path.read_text())
            r["summary"] = dict(duration_s=3)
            path.write_text(json.dumps(r))
            with self.assertRaisesRegex(ValueError, "duration_s"):
                load_case(case)
            r["summary"]["duration_s"] = 2
            path.write_text(json.dumps(r))
            table = case.run / "indicators/indicator_pipe_map.csv"
            with table.open(newline="") as f:
                row = next(csv.DictReader(f))
            row["T_max_C"] = 65
            with table.open("w", newline="") as f:
                writer = csv.DictWriter(f, list(row))
                writer.writeheader()
                writer.writerow(row)
            link = load_case(case)[0]["links"][0]
            self.assertEqual(link["values"]["temperature"], 65)
            self.assertIsNone(link["times"]["temperature"])

    def test_offline_series_pair_actual_reports_and_keep_table_units(self):
        from thapps.dashboard import export_map
        from thapps.results import write_csv_tables

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            case = DashboardChecks().fixture(root)
            frames = {
                "Node Temperature (C)": pd.DataFrame({"a": [5, 6, 7], "b": [21, 22, 24]}),
                "Node Demand (L_min)": pd.DataFrame({"b": [0, 6, 0]}),
                "Link Temperature (C)": pd.DataFrame({"odd": [15, 6, 9]}),
                "Link Flow (L_min)": pd.DataFrame({"odd": [0, 6, -3]}),
            }
            write_csv_tables(frames, case.run / "tables")
            path = case.run / "run_summary.json"
            record = json.loads(path.read_text())
            record["files"] = {"results_csv": "tables/tables.json"}
            record["metadata"]["map_units_per_metre"] = 10
            path.write_text(json.dumps(record))
            output = export_map(
                case.run,
                case.inp,
                root / "check.html",
                series_nodes="b",
                series_links=["odd"],
                series_window_s=(1, 2),
            )
            payload, _ = json.JSONDecoder().raw_decode(
                output.read_text(encoding="utf-8").split("const DATA=", 1)[1]
            )
            data = payload["cases"]["case0"]
            self.assertEqual(data["nodes"][1]["x"], 0.1)
            self.assertEqual(data["series"]["times_s"], [1, 2])
            node, link = data["series"]["traces"]
            self.assertEqual(node["temperature_C"], [22, 24])
            self.assertEqual(node["flow_L_min"], [6, 0])
            self.assertEqual(link["flow_L_min"], [6, -3])
            self.assertEqual(payload["duration_s"], 2)

    def test_series_are_opt_in_and_require_an_explicit_window(self):
        from thapps.dashboard import load_case

        with tempfile.TemporaryDirectory() as folder:
            case = DashboardChecks().fixture(Path(folder))
            with patch("thapps.dashboard.read_result_table") as reader:
                self.assertIsNone(load_case(case)[0]["series"])
                case.series_nodes = ["b"]
                with self.assertRaisesRegex(ValueError, "window"):
                    load_case(case)
                case.series_window_s = (0, 3)
                with self.assertRaisesRegex(ValueError, "within"):
                    load_case(case)
                reader.assert_not_called()
                case.series_window_s = (0, 2)
                reader.side_effect = [
                    pd.DataFrame({"b": [1, 2]}, index=[0, 1]),
                    pd.DataFrame({"b": [1, 2]}, index=[0, 2]),
                ]
                with self.assertRaisesRegex(ValueError, "report times"):
                    load_case(case)


class OfflineHistoryChecks(unittest.TestCase):
    """Exercise the binary format, block boundaries and independent accessory roles."""

    def test_round_trip_resets_the_predictor_for_each_row(self):
        import gzip

        import numpy as np

        from thapps.dashboard import _pack_history_block

        data = np.array([[1.0, 2.0, 2.0, -0.0], [np.nan, -4.2, 0.0, np.pi]], dtype="<f8")
        bodies = []
        for values in (data, data[:, :1]):
            source = values.copy()
            body, count = _pack_history_block(values, {"name": "Mixer Ö"}, {"gainJ": [9.0]})
            contents = gzip.decompress(body)
            self.assertEqual(len(contents), count)
            length = int.from_bytes(contents[:4], "little")
            meta = json.loads(contents[4 : 4 + length])
            self.assertEqual(meta["devices"]["name"], "Mixer Ö")
            self.assertEqual(meta["details"]["gainJ"], [9.0])
            raw = np.frombuffer(contents[4 + length :], dtype="u1").reshape(8, -1)
            words = raw.T.copy().view("<u8").reshape(values.shape)
            rebuilt = np.bitwise_xor.accumulate(words, axis=1)
            self.assertEqual(source.tobytes(), rebuilt.tobytes())
            self.assertEqual(source.tobytes(), values.tobytes())
            bodies.append(body)
        self.assertNotEqual(*bodies)

    def test_unpaired_valve_and_pipe_check_valve(self):
        from thapps.dashboard import _device_reports

        tables = {
            "Link Flow (L_min)": pd.DataFrame({"East": [2.0], "Return": [-1.0]}),
            "Link Status": pd.DataFrame({"East": ["ACTIVE"], "Return": ["CLOSED"]}),
        }
        model = {
            "nodes": [],
            "links": [{"id": "Return", "checkValve": True, "kind": "pipe"}],
            "pumps": [],
        }
        saved = _device_reports(tables.__getitem__, model, [0], None, {"East": "PRV"})
        self.assertEqual(saved["valveIds"], ["East", "Return"])
        self.assertEqual(saved["rows"]["vState"], [[2], [0]])
        self.assertEqual(saved["rows"]["vRequest"], [])
        self.assertEqual(saved["mixers"], [])

    def test_general_block_preserves_interval_and_reversal_at_the_boundary(self):
        from types import SimpleNamespace

        import numpy as np

        from thapps.dashboard import _dashboard_block

        model = {
            "links": [{"id": "A", "length_m": 2.0, "kind": "pipe", "values": {}, "times": {}}],
            "nodes": [],
            "pumps": [],
        }
        metadata = {"fixture_ids": [], "pressure_reporting_kPa_per_m": 9.80665}
        tables = {
            "Link Temperature (C)": [30.0, 32.0, 33.0],
            "Link Flow (L_min)": [0.0, -5.0, 5.0],
            "Link Velocity (m_s)": [0.0, 2.0, 2.0],
            "Radial Heat Transferred (J)": [0.0, 7.0, -4.0],
            "Net Heat Change in Pipes (J)": [0.0, -7.0, 4.0],
        }
        carry = {key: np.zeros(1) for key in ["gainJ", "lossJ", "heaterJ"]}
        ranges = {}
        for times in ([0, 1], [2]):
            def read(key, group):
                return pd.DataFrame({"A": [tables[key][t] for t in times]}, index=times)

            _, _, details, _ = _dashboard_block(
                SimpleNamespace(read=read), model, times, metadata, None, {},
                {2: {"A": 1.5}}, carry, ranges,
            )
        self.assertEqual(details["lossJ"], [7.0])
        self.assertEqual(details["gainJ"], [0.0])
        self.assertEqual(details["cancelJ"], [[0, 1.5]])
        self.assertEqual(carry["gainJ"].tolist(), [5.5])
        self.assertEqual(carry["lossJ"].tolist(), [8.5])
        self.assertEqual(model["links"][0]["times"]["maxFlow"], 1)
        self.assertEqual(ranges["rw"], [-3.5, 2.0])
