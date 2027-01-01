"""The long-run exporter must derive both files from the same block pass."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from thapps.dashboard import Case, export_dashboard, main
from thapps.results import read_plot_series, unpack_html


class DashboardWriterTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.run = self.root / "results"
        indicators = self.run / "indicators"
        indicators.mkdir(parents=True)
        self.inp = self.root / "network.inp"
        self.inp.write_text("[TIMES]\nSTART CLOCKTIME 23:59:58\n[END]\n")
        (self.run / "chunks.jsonl").touch()
        (self.run / "run_summary.json").write_text(json.dumps(dict(
            metadata=dict(time_step_s=1, duration_s=4, fixture_ids=["tap"])
        )))
        (indicators / "indicator_pipe_map.csv").write_text("ID,water_age_mean_final_s\nA,5\n")
        (indicators / "indicator_summary.json").write_text(json.dumps(dict(
            complete=True, duration_s=4, parameters=dict(wall_cardinal_C=[10, 20, 30])
        )))
        self.reads = []
        reads = self.reads

        class Reports:
            def __init__(self, run, record, first, last):
                self.ranges = {}
                if first is not None:
                    self.index = list(range(first, last + 1))

            def _parts(self, name):
                return [(0, dict(end_time_s=4))]

            def read(self, name, group):
                reads.append((name, self.index[0]))
                key = "tap" if name.startswith("Node ") else "A"
                data = [0 if name.startswith("Radial") else t + 1 for t in self.index]
                return pd.DataFrame({key: data}, index=self.index)

        link = dict(id="A", kind="pipe", length_m=3, times={},
                    values=dict(heatIn=0, heatOut=0, fixedTreatment=0))
        model = dict(links=[link], nodes=[], pumps=[], heaters=[])
        for name, value in [
            ("thapps.results._ResultReader", Reports),
            ("thapps.results._radial_reversals", lambda *args: {}),
            ("thapps.dashboard._device_connections", lambda *args: (None, {})),
            ("thapps.dashboard.load_case", lambda spec, **kwargs: (model, {}, None)),
        ]:
            stub = patch(name, value)
            stub.start()
            self.addCleanup(stub.stop)

    def export(self, name="x", block=2, **kwargs):
        return export_dashboard(Case("test", self.run, self.inp),
                                self.root / (name + ".html"), block_reports=block, note=None, **kwargs)

    def test_standard_dashboard_explains_indicators(self):
        template = Path(__file__).parents[1] / "thapps" / "assets" / "network_dashboard.html"
        standard = template.read_text(encoding="utf-8")
        self.assertIn('id="indicatorTerms"', standard)
        self.assertIn("10.1006/jtbi.1993.1099", standard)
        self.assertIn("async function resultRange(", standard)
        with self.assertRaises(TypeError):
            self.export(dashboard_template=lambda text: text)

    def test_export_open_and_share_from_one_command(self):
        page = self.root / "East.html"
        with patch("thapps.dashboard.export_dashboard", return_value=page), \
             patch("thapps.dashboard.open_dashboard") as show:
            main(["--case", "East", str(self.run), str(self.inp), "--output", str(page),
                  "--dashboard", "--open"])
            show.assert_called_once_with(page)
            main(["open", str(page)])
            self.assertEqual(show.call_count, 2)
            show.assert_called_with(page)
        page.write_bytes(b"dashboard")
        data = self.root / "East.thplots"
        with patch("thapps.dashboard.share_dashboard") as share:
            main(["share", str(page), str(data), "--parts", str(self.root / "parts")])
            share.assert_called_once_with(b"dashboard", data, parts=self.root / "parts",
                                          web_url=None, output=None)

    def test_standard_dashboard_is_the_only_export(self):
        from contextlib import redirect_stderr
        from io import StringIO

        page = self.root / "Trial.html"
        args = ["--case", "Trial", str(self.run), str(self.inp), "--output", str(page)]
        with patch("thapps.dashboard.export_dashboard") as export:
            main(args)
            self.assertEqual(export.call_args.args, (Case("Trial", self.run, self.inp), page))
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                main(args + ["--window", "0", "1"])
            export.assert_called_once()

    def test_direct_export_and_no_second_pass(self):
        html = self.export()
        self.assertEqual(sorted(t for k, t in self.reads if k == "Link Flow (L_min)"), [0, 2, 4])
        model, _ = unpack_html(html)
        plots = html.with_suffix(".thplots")
        self.assertEqual(model["history"]["plots"], dict(file=plots.name, bytes=plots.stat().st_size))
        self.assertEqual(model["clockStart"], 86398)
        self.assertNotIn("blocks", model["history"])
        self.assertEqual(len(model["history"]["source"]), 64)
        data = read_plot_series(html, plots, [("temp", "A"), ("demand", "tap")])
        for key in [("temp", "A"), ("demand", "tap")]:
            self.assertEqual(data[key].tolist(), [1., 2., 3., 4., 5.])

    def test_single_html_for_short_cases(self):
        small = self.export("small", 5)
        self.assertTrue(small.exists())
        self.assertFalse(small.with_suffix(".thplots").exists())

    def test_shared_map_controls_and_scope(self):
        page = self.export().read_text(encoding="utf-8")
        for name in ("cameraBar", "cameraIn", "cameraOut", "cameraFit", "gridControl", "gridNote"):
            self.assertEqual(page.count(f'id="{name}"'), 1)
        self.assertNotIn('class="mapCtrl"', page)
        handler = page.split("$('scope').onchange=", 1)[1].split("};", 1)[0]
        self.assertNotIn("fit()", handler)
        self.assertNotIn("chooseLink(", handler)
        self.assertIn("drawMaps()", handler)
        self.assertIn("inspect()", handler)

    def test_heater_tables_and_plot_order(self):
        page = self.export().read_text(encoding="utf-8")
        self.assertLess(page.index('id="equipment"'), page.index('id="heaterAudit"'))
        self.assertLess(page.index('id="heaterAudit"'), page.index('id="heaterFlows"'))
        self.assertLess(page.index('id="heaterFlows"'), page.index('id="pinned"'))
        for ids in (("heatersTab", "linksTab", "nodesTab", "valvesTab", "pumpsTab"),
                    ("heaterFields", "linkFields", "nodeFields", "valveFields", "pumpFields"),
                    ("heaterPanel", "linkPanel", "nodePanel", "valvePanel", "pumpPanel")):
            indices = [page.index(f'id="{name}"') for name in ids]
            self.assertEqual(indices, sorted(indices))

    def test_previous_export_is_untouched(self):
        old = self.root / "x.unrelated"
        old.write_bytes(b"prior")
        self.export()
        self.assertEqual(old.read_bytes(), b"prior")
        self.assertTrue(old.with_suffix(".thplots").exists())

    def test_existing_plot_file_is_preserved(self):
        path = self.root / "x.thplots"
        path.write_bytes(b"prior")
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(path.read_bytes(), b"prior")
        self.assertFalse(path.with_suffix(".html").exists())

    def test_incomplete_set_stays_in_staging(self):
        with patch("thapps.results.PlotWriter.finish", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.export()
        self.assertFalse(list(self.root.glob("x.*")))
