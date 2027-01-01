"""Check the worked examples against the network shipped in this checkout."""
from html import unescape
from pathlib import Path
import json
import math
import re
import tomllib
import unittest

from openpyxl import load_workbook

import thapps

ROOT = Path(__file__).resolve().parents[1]
SCHOOL = ROOT / 'examples' / 'school'
GUIDE = (ROOT / 'docs' / 'interactive' / 'mixers_and_heaters.html').read_text(encoding='utf-8')


class DocumentationTests(unittest.TestCase):
    def test_mixer_table_uses_actual_s0_supply_lists_and_modes(self):
        book = load_workbook(SCHOOL / 'inputs' / 'network_properties.xlsx', read_only=True, data_only=True)
        try:
            rows = iter(book['Valves'].values)
            next(rows)
            valves = {str(name): [str(v) for v in fields[:3]] for name, *fields in rows}
        finally:
            book.close()
        group = GUIDE.split('<section id="school"', 1)[1].split('</section>', 1)[0]
        table = group.split('<tbody>', 1)[1].split('</tbody>', 1)[0]
        shown = {}
        for row in re.findall(r'<tr[^>]*>(.*?)</tr>', table, re.S):
            cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.S)
            name, *values = [unescape(re.sub('<[^>]+>', '', cell)).strip() for cell in cells]
            shown[name] = values
        self.assertEqual(set(shown), {'TMV_CENTRAL', 'TMV_LOCAL_6', 'TMV_B11', 'TMV_B12'})
        for name, fields in shown.items():
            with self.subTest(mixer=name):
                self.assertEqual(fields, valves[name])

    def test_heater_members_match_the_inp(self):
        inp = (SCHOOL / 'inputs' / 'network.inp').read_text(encoding='utf-8-sig')
        rows = [line.split() for line in inp.splitlines() if line.lstrip().startswith('HWH_3__')]
        pipes = {row[0][7:]: [float(row[4]), float(row[3])] for row in rows}
        entries = re.search(r'const entries=(\[.*?\]);', GUIDE, re.S)
        shown = json.loads(entries.group(1).replace("'", '"'))
        self.assertEqual({name: [d, length] for name, d, length in shown}, pipes)
        for node in re.findall(r'HP_S\d+_N\d+', GUIDE):
            self.assertIn(node, {name for row in rows for name in row[1:3]})
        litres = sum(math.pi * d * d * length / 4000 for _, d, length in shown)
        self.assertAlmostEqual(litres, 2500, places=2)

    def test_gallery_entry_points(self):
        readme = (SCHOOL / 'README.md').read_text(encoding='utf-8')
        self.assertIn('## Try the example\n', readme)
        for name in ['basic', 'school', 'heat']:
            self.assertIn(f'<section id="{name}"', GUIDE)
            self.assertIn(f'aria-controls="{name}"', GUIDE)

    def test_source_and_citation_versions(self):
        project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
        self.assertEqual(thapps.__version__, project['project']['version'])
        self.assertIn(f'version: "{thapps.__version__}"',
                      (ROOT / 'CITATION.cff').read_text(encoding='utf-8').splitlines())
