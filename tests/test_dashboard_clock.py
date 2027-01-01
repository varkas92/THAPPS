"""Display clock regressions. No solver, simulation results or history needed."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from thapps.dashboard import _dashboard_clock_start


class DashboardClockTests(TestCase):
    def test_metadata_takes_priority(self):
        for value in ("06:00", "Thursday 06:00", "23:59:50", 0):
            with self.subTest(value=value):
                self.assertEqual(_dashboard_clock_start({"clock_start": value}, None), value)

    def test_inp_start_clock(self):
        with TemporaryDirectory() as d:
            inp = Path(d) / "network.inp"
            for spec, seconds in (
                ("23:59:59", 86399),
                ("12:00 AM", 0),
                ("12:00 pm", 43200),
                ("1:30 PM", 48600),
                ("6:05:12", 21912),
                ("2", 7200),
                ("24:72", None),
                ("", None),
            ):
                with self.subTest(spec=spec):
                    inp.write_text(
                        "[TITLE]\nSTART CLOCKTIME 10:00\n[Times]\n"
                        f" start   clocktime  {spec} ; display time\n[END]\n",
                        encoding="utf-8-sig",
                    )
                    self.assertEqual(_dashboard_clock_start({}, inp), seconds)
