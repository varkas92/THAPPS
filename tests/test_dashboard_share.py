"""Check local release parts and the optional public HTTPS configuration."""

import base64
import gzip
import hashlib
import json
from pathlib import Path
import ast
import sys
from zipfile import ZipFile
from http.client import HTTPConnection
from urllib.parse import urlsplit
from threading import Thread
import struct
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase

from thapps.dashboard import local_server, partition, share_dashboard, verify_bound
from thapps.results import MAGIC


class ShareTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "S0.thplots"
        self.dest = self.root / "download"
        self.source = "f"*64
        model = dict(history=dict(block=360, source=self.source), surface=dict(duration=360))
        plain = gzip.compress(b"test data")
        part = hashlib.sha256(plain).digest() + plain
        index = json.dumps(dict(format=2, tile=6120, block=360, span=6120, n=361, source=self.source,
                                sizes=[len(part)]*51, raw=[0], maps=[1, 45], bands=[49])).encode()
        self.data = MAGIC + part*51 + index + hashlib.sha256(index).digest() + struct.pack("<I", len(index)) + MAGIC
        self.path.write_bytes(self.data)
        model['history'].update(plots=dict(file=self.path.name, bytes=len(self.data)),
                                indexDigest=hashlib.sha256(index).hexdigest())
        packed = base64.b64encode(gzip.compress(json.dumps(model).encode()))
        template = Path(__file__).parents[1] / "thapps/assets/network_dashboard.html"
        self.page = template.read_bytes().replace(b"{{model.b64}}", packed)

    def run_export(self, **options):
        return share_dashboard(self.page, self.path, note=lambda _: None, reserve=0, **options)

    def test_s0_dimensions_and_release_bound(self):
        sizes = partition(10326848163)
        self.assertEqual(len(sizes), 5)
        self.assertEqual(sum(sizes), 10326848163)
        self.assertLess(max(sizes), 2**31)
        self.assertLessEqual(max(sizes)-min(sizes), 1)

    def test_check_and_split(self):
        self.run_export()
        self.assertEqual(list(self.root.iterdir()), [self.path])
        self.run_export(parts=self.dest, cap=800, notices={"LICENSE.txt": b"test notice"})
        self.assertEqual((self.dest/"LICENSE.txt").read_bytes(), b"test notice")
        parts = sorted(self.dest.glob("*.thplots"))
        self.assertGreater(len(parts), 1)
        self.assertEqual(self.data, b"".join(p.read_bytes() for p in parts))
        self.assertEqual((self.dest/"S0.html").read_bytes(), self.page)
        for line in (self.dest/"SHA256SUMS.txt").read_text().splitlines():
            sha, name = line.split("  ")
            self.assertEqual(sha, hashlib.sha256((self.dest/name).read_bytes()).hexdigest())
        with self.assertRaises(ValueError):
            self.run_export(parts=self.dest, cap=800)
        self.assertEqual(self.path.read_bytes(), self.data)

    def test_corruption_and_incomplete_sets(self):
        for at in [100, -46]:
            damaged = bytearray(self.data)
            damaged[at] ^= 1
            self.path.write_bytes(damaged)
            with self.assertRaises(ValueError):
                self.run_export(parts=self.dest, cap=800)
            self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_explicit_origin_only(self):
        output = self.root/"school.html"
        for url in ["http://invalid/a", "https://a.invalid/b?secret=t", "https://a.invalid/b#s",
                    "https://me@a.invalid/x", "https://a.invalid/x\n", "https://a.invalid;connect-src *"]:
            with self.assertRaises(ValueError):
                self.run_export(web_url=url, output=output)
            self.assertFalse(output.exists())
        url = "https://data.example.org/path/S0.thplots"
        self.run_export(web_url=url, output=output)
        body = output.read_bytes()
        self.assertIn(b"connect-src https://data.example.org", body)
        self.assertIn(url.encode(), body)
        self.assertNotIn(b"<!--THAPPS_LOCAL_RESULTS-->", body)
        self.assertNotIn(str(self.root).encode(), body)
        with self.assertRaises(FileExistsError):
            self.run_export(web_url=url, output=output)

    def test_standard_download_can_move_without_losing_its_results(self):
        self.run_export(parts=self.dest, cap=800)
        folder = self.dest.rename(self.root / "Moved example")
        def check(name, success):
            app = folder / (name + ".viewer.pyz")
            result = subprocess.run([sys.executable, "-I", "-S", "-B", str(app), "--check"],
                                    text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
            with ZipFile(app) as z:
                return ast.literal_eval(z.read("__main__.py").decode().split("open_bound(")[1].split(")\n")[0])

        original = check("S0", True)
        self.assertEqual(list(folder.glob("*.html")), [folder / "S0.html"])
        self.assertEqual(list(folder.glob("*.viewer.pyz")), [folder / "S0.viewer.pyz"])
        self.assertEqual(len(list(folder.glob("*.thplots"))), len(original["parts"]))
        page, source, identity = verify_bound(folder, original)
        self.assertEqual(page, self.page)
        with local_server(page, source, expected=identity, digest=original["index"]) as server:
            thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            url = urlsplit(server.url)
            conn = HTTPConnection(url.hostname, url.port, timeout=4)
            try:
                n = original["parts"][0][1]
                conn.request("GET", url.path + "result", headers={"Range": f"bytes={n-2}-{n+1}"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.read(), self.data[n-2:n+2])
            finally:
                conn.close()
                server.shutdown()
                thread.join(1)
        (folder / "S0.html").write_bytes(self.page + b"changed")
        check("S0", False)
        (folder / "S0.html").write_bytes(self.page)
        check("S0", True)
        first = folder / original["parts"][0][0]
        first.write_bytes(b"x" * first.stat().st_size)
        check("S0", False)
        first.unlink()
        check("S0", False)
        with self.assertRaisesRegex(ValueError, "Missing"):
            verify_bound(folder, original)

    def test_different_data_name_and_damaged_identity(self):
        self.path = self.path.rename(self.root / "another-run.thplots")
        with self.assertRaisesRegex(ValueError, "another dashboard"):
            self.run_export()
        self.path = self.path.rename(self.root / "S0.thplots")
        with self.assertRaises(TypeError):
            self.run_export(parts=self.dest, cap=800, additional_views={"other.html": self.page})
        self.assertFalse(self.dest.exists())
