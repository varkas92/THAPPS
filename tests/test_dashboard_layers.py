"""Test dashboard geometry, units, indicator layers and recorded input identities."""

import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from thapps.dashboard import Case, _inp_geometry, load_case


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

    def test_arbitrary_network_and_fixed_link_metric(self):
        with tempfile.TemporaryDirectory() as folder:
            case = self.fixture(Path(folder))
            model, _, audit = load_case(case)
            self.assertTrue(audit["inp_hash_matches_run"])
            self.assertEqual(model["label"], "Example <1>")
            self.assertIn("demand", [node["role"] for node in model["nodes"]])
            link = model["links"][0]
            self.assertEqual(link["values"]["fixedTreatment"], 0.04)
            self.assertEqual(link["times"]["fixedTreatment"], 1)
            self.assertEqual(link["paired_minimum_at_peak"]["bulkD"], 1.0)

    def test_interpolate_elevation_along_a_bend(self):
        from thapps.dashboard import _pipe_points

        points = _pipe_points([0, 0, 1], [3, 4, 8], [(3, 0)])
        self.assertEqual(points, [[0, 0, 1], [3, 0, 4], [3, 4, 8]])

    def test_changed_geometry_is_rejected_without_altering_input(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            case = self.fixture(root)
            case.inp.write_text(case.inp.read_text() + "\n;changed")
            with self.assertRaisesRegex(ValueError, "INP does not match"):
                load_case(case)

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
                link = load_case(case)[0]["links"][0]
            for key in ("heatIn", "heatGross", "heatPeakIn", "heatPeakGross"):
                self.assertEqual(link["times"][key], 1)
            for key in ("heatOut", "heatPeakOut"):
                self.assertIsNone(link["times"][key])
                self.assertEqual(link["values"][key], 0)

    def test_us_pipe_units_are_converted_independently_of_map_coordinates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            case = self.fixture(root, us=True)
            link = _inp_geometry(case.inp).get_link("odd")
            self.assertAlmostEqual(link.length, 1)
            self.assertAlmostEqual(link.diameter, 0.02)
            load_case(case)


class MapChecks(unittest.TestCase):
    def test_filter_metadata_cannot_change_full_domain_maxima(self):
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
        self.assertEqual(set(h), {"TWPE_hot", "TWPE_cold", "TWBE_hot", "TWBE_cold"})
        self.assertEqual(_map_headline(links, {}), h)
        summary["TWPE_hot_screened_max_s"] = 123
        self.assertEqual(_map_headline(links, summary), h)
        summary["TWPE_hot_max_s"] = 25 * 3600
        with self.assertRaisesRegex(ValueError, "disagree"):
            _map_headline(links, summary)

    def test_checks_saved_duration_and_temperature_time_is_paired(self):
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


class OfflineHistoryChecks(unittest.TestCase):
    """Exercise the binary format, block boundaries and independent accessory roles."""

    def test_round_trip_resets_the_predictor_for_each_row(self):
        import numpy as np

        from thapps.results import planes

        data = np.array([[1.0, 2.0, 2.0, -0.0], [np.nan, -4.2, 0.0, np.pi]], dtype="<f8")
        bodies = []
        for values in (data, data[:, :1]):
            source = values.copy()
            body = planes(values)
            raw = np.frombuffer(body, dtype="u1").reshape(8, -1)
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
