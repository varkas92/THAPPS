"""Check transported histories and energy records against small independent balances."""

import csv
import json
import math
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from thapps.heat_loss import ENERGY, reduce_radial
from thapps.indicators import (
    HISTORY,
    IndicatorTracker,
    ctmi,
    default_surface_settings,
    envelope,
    inactivation_rate,
    increment,
    reset_distribution,
)


class ParcelHistoryChecks(unittest.TestCase):
    """Keep the exposure and treatment of each real contributor together."""

    @staticmethod
    def repartition(parts, packages):
        pipe = SimpleNamespace(
            packages=[{"volume": v} for v in packages], volume=math.fsum(packages)
        )
        tracker = SimpleNamespace(
            links={"a": pipe},
            plan={"a": [(v, ((i, i, 2 * i, 3 * i),)) for i, v in enumerate(parts)]},
            age_plan={},
            age_duration=1.0,
            age_wall_s=0.0,
            wall_s=0.0,
        )
        IndicatorTracker.apply_plan(tracker)
        return [[row[0] for row in p[HISTORY]] for p in pipe.packages]

    def test_matching_boundaries_with_different_partitions(self):
        # 0.1 L and 0.2 L together occupy exactly the first 0.3 L.
        split = [0.0001, 0.0002, 0.0004]
        joined = [0.0003, 0.0004]
        self.assertEqual(self.repartition(split, joined), [[0, 1], [2]])
        self.assertEqual(self.repartition(joined, split), [[0], [0], [1]])

    def test_small_physical_overlap_still_contributes(self):
        # A real 1e-13 m³ overlap is much larger than arithmetic round-off.
        split = [0.0001, 0.0002000000001, 0.0003999999999]
        self.assertEqual(self.repartition(split, [0.0003, 0.0004]), [[0, 1], [1, 2]])
        self.assertEqual(self.repartition([0.0003, 0.0004], split), [[0], [0, 1], [1]])

    def test_distinct_extremes_preserve_treatment_pairs(self):
        rows = [(1, 13, 2, 9), (4, 5, 7, 8), (3, 18, 1, 5), (9, 12, 0, 1), (5, 10, 5, 20)]
        first = envelope([rows[:3]])
        combined = envelope([first, rows[3:]])
        self.assertEqual(combined, tuple(sorted(rows[:4])))
        self.assertEqual(increment((rows[0],), 2, 3, True), ((3, 15, 5, 12),))
        self.assertEqual(reset_distribution((rows[0],)), ((0, 13, 2, 9),))

    def test_ctmi_selections_leave_the_tlrp_reference_unchanged(self):
        original = default_surface_settings()
        other = default_surface_settings((10, 35, 45))
        self.assertNotEqual(original["wall_cardinal_C"], other["wall_cardinal_C"])
        self.assertEqual(original["inactivation"], other["inactivation"])
        self.assertIn("10.1371/journal.pone.0134726", original["inactivation"]["source"])
        self.assertIsNot(original["inactivation"]["log10_per_s"], other["inactivation"]["log10_per_s"])

    def test_dimensionless_response_and_log_rate(self):
        self.assertEqual([ctmi(t, (15, 37, 50)) for t in (14, 15, 37, 50, 51)], [0, 0, 1, 0, 0])
        data = {"temperature_C": [50, 60], "log10_per_s": [0.001, 0.1]}
        self.assertEqual(inactivation_rate(49, data), 0)
        self.assertAlmostEqual(inactivation_rate(55, data), 0.01)
        self.assertEqual(inactivation_rate(70, data), 0.1)


class RadialEnergyChecks(unittest.TestCase):
    def test_coupled_totals_keep_two_directions_within_a_report(self):
        from tests.support.coupled_tmvs import hierarchical_case
        from thapps.coupled import CouplingOptions, run_coupled
        from thapps.heat_loss import build_coupled_heat_loss_tables
        from thapps.results import ChunkedResultStore
        from thapps.temperature import ThermalOptions, advance_thermal_interval

        def simulate(folder=None):
            wn, inputs, props = hierarchical_case(stagnant=True)
            options = CouplingOptions(
                zero_fcv_mode="closed", tmv_fcv_control="single_regulated", tmv_demand_substeps=5
            )
            energy = iter([7.0, -3.0, -8.0, 5.0, 0.0, -2.0])

            def inject(*args, **kwargs):
                summary = advance_thermal_interval(*args, **kwargs)
                summary.radial_heat_out_J["OUT_B1"] = next(energy)
                return summary

            sink = ChunkedResultStore(folder, inputs, chunk_frames=2) if folder else None
            with patch("thapps.coupled.advance_thermal_interval", side_effect=inject):
                return run_coupled(
                    wn, inputs, props, duration_s=2, time_step_s=1, note=None,
                    coupling_options=options, result_sink=sink,
                    thermal_options=ThermalOptions(
                        radial=False, axial_conduction=False, axial_convection=False
                    ),
                )

        def check(run):
            tables = build_coupled_heat_loss_tables(run)
            totals = tables["Aggregated Heat Transferred (J)"]
            self.assertEqual(totals["Net radial out (J)"].tolist(), [0, 1, -2])
            self.assertEqual(totals["Pipes to room (J)"].tolist(), [0, 12, 0])
            self.assertEqual(totals["Room to pipes (J)"].tolist(), [0, 11, 2])
            self.assertEqual(run.heat["OUT_B1"]["sum_pos"], 12)
            self.assertEqual(run.heat["OUT_B1"]["sum_neg"], -13)

        check(simulate())
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "run"
            saved = simulate(root)
            check(saved.read_window(0, 2))
            one = saved.read_window(1, 1)
            self.assertEqual(one.heat["OUT_B1"]["sum_neg"], -11)
            self.assertEqual(saved.read_window(2, 2).heat["OUT_B1"]["sum_neg"], -2)
            lengths = {n: p.length for n, p in saved.network.pipes() if p.thermal_kind == "pipe"}
            result = reduce_radial(root, "test", lengths, 2, note=None, verify_indicators=False)
            self.assertEqual(result.loc["OUT_B1", "Q_gross_J"], 25)

            # The same event can be stored twice but must be counted once.
            indicators = root / "indicators"
            indicators.mkdir(exist_ok=True)
            (indicators / "indicator_summary.json").write_text(json.dumps(dict(
                radial_reversal_rows=1, Q_r_in_J=13, Q_r_out_J=12, Q_r_gross_J=25
            )), encoding="utf-8")
            csv_path = indicators / "radial_reversals.csv"
            header = "time_s,ID,each_direction_J\n"
            csv_path.write_text(header + "1,OUT_B1,11\n", encoding="utf-8")
            check(saved.read_window(0, 2))
            self.assertEqual(reduce_radial(root, "test", lengths, 2, note=None)
                             .at["OUT_B1", "peak_gross_W"], 23)

            # Simulate an older stream with only the indicator CSV.
            index = root / "chunks.jsonl"
            parts = [json.loads(line) for line in index.read_text(encoding="utf-8").splitlines()]
            for part in parts:
                part.pop("radial_reversals_J", None)
            index.write_text("\n".join(map(json.dumps, parts)), encoding="utf-8")
            check(saved.read_window(0, 2))
            self.assertEqual(saved.read_window(2, 2).heat["OUT_B1"]["sum_neg"], -2)

    def test_same_total_on_another_pipe_or_report_is_rejected(self):
        from thapps.results import _radial_reversals

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "indicators").mkdir()
            path = root / "indicators" / "radial_reversals.csv"
            path.write_text("time_s,ID,each_direction_J\n1,a,3\n", encoding="utf-8")
            index = root / "chunks.jsonl"
            for entry in ([1, "b", 3], [2, "a", 3], [1, "a", 3.1]):
                with self.subTest(entry=entry):
                    index.write_text(json.dumps(dict(
                        frames=3, start_time_s=0, end_time_s=2, radial_reversals_J=[entry]
                    )), encoding="utf-8")
                    for times in (None, {1, 2}):
                        with self.assertRaisesRegex(ValueError, "reversals differ"):
                            _radial_reversals(root, {"a", "b"}, {"radial_reversal_rows": 1},
                                              times=times)

    def test_index_corrections_are_unique_and_belong_to_their_chunk(self):
        from thapps.results import _radial_reversals

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for events in (
                [[1, "a", 3], [1, "a", 3]], [[0, "a", 3]], [[2, "a", 3]],
                [[1, "missing", 3]], [[1, "a", 0]], [[0.5, "a", 3]]
            ):
                with self.subTest(events=events):
                    (root / "chunks.jsonl").write_text(json.dumps(dict(
                        frames=2, radial_reversals_J=events
                    )), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        _radial_reversals(root, {"a"}, {})

    def test_direction_changes_across_reports_and_chunks(self):
        # At t=1 the first pipe loses 7 J and gains 3 J. The chunk stores
        # +4 J net and the reversal record restores 3 J in each direction.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            indicators = root / "indicators"
            indicators.mkdir()

            def write(path, data):
                path.write_text(json.dumps(data), encoding="utf-8")

            write(root / "stream_status.json", dict(
                status="COMPLETED", report_frames=4, last_report_time_s=3,
                pending_chunk=None, chunk_frames=2, committed_chunks=2,
            ))
            write(root / "run_summary.json", dict(
                metadata=dict(duration_s=3, time_step_s=1, complete=True)
            ))
            write(indicators / "indicator_summary.json", dict(
                radial_reversal_rows=1, Q_r_in_J=19, Q_r_out_J=15, Q_r_gross_J=34
            ))
            with (indicators / "radial_reversals.csv").open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows([("time_s", "ID", "each_direction_J"), (1, "a", 3)])
            parts = []
            for i, rows in enumerate(([(0, 0, 0), (1, -4, 4)], [(2, 1, -8), (3, -4, 7)])):
                table = root / f"data{i}.csv"
                with table.open("w", newline="", encoding="utf-8") as f:
                    csv.writer(f).writerows([("time_s", "b", "a"), *rows])
                name = f"part{i}.json"
                write(root / name, {"tables": {ENERGY: {"file": table.name, "rows": 2}}})
                parts.append(json.dumps({"frames": 2, "heat": name}))
            (root / "chunks.jsonl").write_text("\n".join(parts), encoding="utf-8")
            results = reduce_radial(root, "check", {"a": 2, "b": 1}, 3, note=None)
            a = results.loc["a"]
            self.assertEqual((a.Q_in_J, a.Q_out_J, a.Q_gross_J), (11, 14, 25))
            self.assertAlmostEqual(a.Q_gross_kWh_per_m, 25 / (2 * 3600000), places=13)
            self.assertEqual((a.peak_gross_W_per_m, a.peak_gross_time_s), (5, 1))
            self.assertEqual((a.peak_gain_time_s, a.peak_loss_time_s), (2, 1))
            self.assertEqual(results.at["b", "peak_gain_time_s"], 1)
            self.assertEqual(results.at["b", "Q_in_last_gain_s"], 3)
            (root / "data1.csv").write_text("time_s,b,a\n1,1,-8\n3,-4,7\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "misaligned"):
                reduce_radial(root, "check", {"a": 2, "b": 1}, 3, note=None)


class InnerSurfaceChecks(unittest.TestCase):
    """Compare fixed wetted-surface rates with the original bulk proxy."""

    cardinal = [10, 38, 48]
    curve = {"temperature_C": [50, 60], "log10_per_s": [0.001, 0.1]}

    def test_nonlinear_contacts_and_heater(self):
        from thapps.indicators import surface_rates

        hot = dict(volume=3, temperature_s_in=60)
        warm = dict(volume=1, temperature_s_in=38)
        link = SimpleNamespace(volume=4, packages=[hot, warm], thermal_kind="pipe")
        rate, log_rate = surface_rates(link, self.cardinal, self.curve)
        self.assertAlmostEqual(rate, 0.25)
        self.assertAlmostEqual(log_rate, 0.075)
        self.assertNotEqual(rate, ctmi(54.5, self.cardinal))
        link.packages.reverse()
        self.assertEqual(surface_rates(link, self.cardinal, self.curve), (rate, log_rate))
        link.thermal_kind, link.temperature = "heater", 60
        self.assertEqual(surface_rates(link, self.cardinal, self.curve), (0.0, 0.1))

    def test_capture_precedes_merging_and_applies_once_per_interval(self):
        from tests.support.thermal_stability import make_context
        from thapps.temperature import ThermalOptions, advance_thermal_interval, make_package

        ctx = make_context(
            {"a": (0, 0, 0), "b": (1, 0, 0)},
            [dict(name="p", start="a", end="b", length=1, diameter=.01, initial=30)],
            options=ThermalOptions(integration_method="implicit", separate_pipe_wall=True),
        )
        p = ctx.wn.get_link("p")
        p.packages = [
            make_package(p.volume / 4, 30, "p", surface_inner=38),
            make_package(3 * p.volume / 4, 30, "p", surface_inner=60),
        ]
        cfg = dict(
            wall_cardinal_C=self.cardinal, bulk_cardinal_C=self.cardinal,
            inactivation=self.curve, domains={"p": "hot_water_distribution"},
            fixed_location_temperature="inner_surface",
        )
        with self.assertRaises(ValueError):
            IndicatorTracker(ctx, dict(cfg, fixed_location_temperature="unknown"))
        tracker = ctx.indicators = IndicatorTracker(ctx, cfg)
        first = advance_thermal_interval(ctx, {"p": 0}, {}, 0.2)
        self.assertEqual(len(p.packages), 1)
        self.assertEqual(tracker.twpe["p"], 0.0)
        tracker.end_interval(first, SimpleNamespace(), 0.2)
        self.assertAlmostEqual(tracker.twpe["p"], 0.25 * .2)
        self.assertAlmostEqual(tracker.tlrp_location["p"], 0.075 * .2)
        self.assertAlmostEqual(tracker.bulk_proxy_twpe["p"], ctmi(30, self.cardinal) * .2)
        self.assertEqual(tracker.bulk_proxy_tlrp["p"], 0)
        self.assertAlmostEqual(p.packages[0][HISTORY][0][0], ctmi(30, self.cardinal) * .2)
        self.assertEqual(p.packages[0][HISTORY][0][2], 0)
        surface = p.packages[0]["temperature_s_in"]
        second = advance_thermal_interval(ctx, {"p": 0}, {}, 0.8)
        tracker.end_interval(second, SimpleNamespace(), 0.8)
        self.assertAlmostEqual(tracker.twpe["p"], 0.05 + ctmi(surface, self.cardinal) * .8)
        self.assertAlmostEqual(tracker.time_s, 1)
        self.assertAlmostEqual(tracker.tlrp_location_first_max["p"], .2)


class SurfaceDurationChecks(unittest.TestCase):
    """Offline temperature weighting must preserve the accepted contact durations."""

    def test_multiple_contacts_refinement_and_empty_bins(self):
        from thapps.indicators import SurfaceDuration, reweight_surface
        import numpy as np

        pipe = SimpleNamespace(thermal_kind="pipe", volume=4,
                               packages=[dict(volume=1, temperature_s_in=14.01),
                                         dict(volume=3, temperature_s_in=14.04)])
        heater = SimpleNamespace(thermal_kind="heater", temperature=61.5, packages=[])
        links = dict(p=pipe, h=heater)
        record = SurfaceDuration(links, 20)
        record.capture(links)
        pipe.packages = [dict(volume=4, temperature_s_in=50.0)]
        record.commit(0.2)
        for _ in range(4):
            record.capture(links)
            record.commit(0.2)
        with self.assertRaises(ValueError):
            record.commit(0.2)
        with tempfile.TemporaryDirectory() as directory:
            report = record.save(directory, 1.0, True)
            path = Path(directory) / report["file"]
            self.assertEqual(report["accepted_intervals"], 5)
            total = reweight_surface(path, np.ones_like)
            self.assertEqual(total, {"p": 1.0, "h": 1.0})
            linear = reweight_surface(path, lambda t: t)
            self.assertAlmostEqual(linear["p"], 0.05 * 14.01 + 0.15 * 14.04 + 0.8 * 50)
            self.assertAlmostEqual(linear["h"], 61.5)
            self.assertAlmostEqual(reweight_surface(path, lambda t: t >= 50)["p"], .8)
            with self.assertRaises(ValueError):
                record.save(directory, 2.0, True)
            record.save(directory, 1.0, False)
            with self.assertRaises(ValueError):
                reweight_surface(path, np.ones_like)

    def test_edge_values_and_extended_range(self):
        from thapps.indicators import SurfaceDuration, reweight_surface
        import numpy as np

        pipe = SimpleNamespace(thermal_kind="pipe", volume=1)
        links = {"pipe": pipe}
        record = SurfaceDuration(links, 20)
        values = [-0.25, 22.0, np.nextafter(50., 0.), 50., 50.05, 100., 100.2]
        for t in values:
            pipe.packages = [dict(volume=1, temperature_s_in=t)]
            record.capture(links)
            record.commit(1)
        with tempfile.TemporaryDirectory() as directory:
            name = record.save(directory, len(values), True)["file"]
            path = Path(directory) / name
            self.assertAlmostEqual(reweight_surface(path, lambda t: t)["pipe"], sum(values))
            self.assertEqual(reweight_surface(path, lambda t: t >= 50)["pipe"], 4)
            self.assertEqual(reweight_surface(path, lambda t: t >= 50.05)["pipe"], 3)
