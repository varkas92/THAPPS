"""Automatic local opening, fixed data binding and bounded file access."""

import base64
import gzip
import json
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from thapps.dashboard import companion, local_server, open_dashboard


class ViewerTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.html = Path(tmp.name) / "My case 1.html"
        self.history = self.html.with_suffix(".other")
        self.index = self.html.with_suffix(".thplots")
        self.page = (Path(__file__).parents[1] / "thapps/assets/network_dashboard.html").read_bytes()
        self.html.write_bytes(self.page)

    def test_embedded_ignores_files_and_indexed_requires_matching_data(self):
        def save(history):
            packed = base64.b64encode(gzip.compress(json.dumps({"history": history}).encode()))
            self.html.write_bytes(self.page.replace(b"{{model.b64}}", packed))

        with patch("thapps.dashboard.webbrowser.open") as browser, patch("thapps.dashboard.launch") as serve:
            self.history.write_bytes(b"history")
            self.index.write_bytes(b"unrelated")
            save(None)
            open_dashboard(self.html)
            browser.assert_called_once_with(self.html.as_uri())
            save({"plots": {"file": self.index.name, "bytes": 500}, "indexDigest": "1"*64})
            with self.assertRaisesRegex(ValueError, "different export"):
                open_dashboard(self.html)
            self.index.rename(self.index.with_name("backup.thplots"))
            with self.assertRaisesRegex(ValueError, "Keep My case 1.thplots"):
                open_dashboard(self.html)
            serve.assert_not_called()
            browser.assert_called_once()
        with self.assertRaises(ValueError):
            companion(self.html, self.history)
        with self.assertRaises(ValueError):
            local_server(self.page, self.history)

    def test_no_manual_picker_or_success_banner(self):
        for marker in (b">Open results</button>", b'accept=".thplots"', b'id="attachHistory"',
                       b"historyPick", b"selectedResults(", b"Full results", b"Optimised maps and plots"):
            self.assertNotIn(marker, self.page)
        self.assertIn(b"await requireResults()", self.page)
        self.assertNotIn(b"connect-src 'self'", self.page)

    def start(self):
        self.index.write_bytes(b"0123456789")
        server = local_server(self.page, self.index)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.shutdown)
        url = urlsplit(server.url)

        def get(name="result", **headers):
            conn = HTTPConnection(url.hostname, url.port, timeout=4)
            try:
                conn.request("GET", url.path + name, headers=headers)
                response = conn.getresponse()
                return response.status, response.headers, response.read()
            finally:
                conn.close()

        return get

    def test_only_one_file_and_exact_ranges(self):
        get = self.start()
        status, headers, page = get("")
        self.assertEqual(status, 200)
        self.assertIn(b'"name": "My case 1.thplots"', page)
        self.assertIn(b"connect-src 'self'", page)
        self.assertEqual(self.html.read_bytes(), self.page)
        for bad in ("", "bytes=1-", "bytes=8-10", "bytes=4-3", "bytes=0-0,4-5"):
            self.assertEqual(get(Range=bad)[0], 416)
        for start, end in ((0, 0), (5, 8), (9, 9)):
            span = f"{start}-{end}"
            status, headers, body = get(Range="bytes=" + span)
            self.assertEqual(status, 206)
            self.assertEqual(headers["Content-Range"], f"bytes {span}/10")
            self.assertEqual(body, b"0123456789"[start:end + 1])
        self.assertEqual(get("elsewhere", Range="bytes=0-0")[0], 404)
        self.assertEqual(get(Host="elsewhere", Range="bytes=0-0")[0], 403)
        self.index.write_bytes(b"changed")
        self.assertEqual(get(Range="bytes=0-0")[0], 409)
        self.index.unlink()
        self.assertEqual(get(Range="bytes=0-0")[0], 410)
