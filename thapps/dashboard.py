"""Export, open and share interactive THAPPS dashboards."""

from __future__ import annotations

# Portable dashboard launcher. Keep this section standard-library only.
import argparse
import base64
import gzip
import hashlib
import json
import os
import re
import secrets
import sys
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


_MARKER = b"<!--THAPPS_LOCAL_RESULTS-->"
_POLICY = b"worker-src blob:; img-src data:"


def companion(html, results=None):
    """Resolve one local sibling, never a path from the HTML or a web request."""
    if html is not None and results is not None:
        raise ValueError("Open the dashboard with its own data in the same folder.")
    if results is None:
        results = Path(html).with_suffix(".thplots")
        if not results.is_file():
            return None
    path = Path(results).expanduser().absolute()
    if path.suffix.lower() != ".thplots":
        raise ValueError("Select the matching .thplots file.")
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected a regular results file at {path}")
    return path


def _identity(stream):
    s = os.fstat(stream.fileno())
    return s.st_dev, s.st_ino, s.st_mtime_ns, s.st_size


def _signature(path):
    """Cheap protection against a renamed or swapped part, including middle parts."""
    with path.open("rb") as stream:
        size = _identity(stream)[-1]
        digest = hashlib.sha256(stream.read(65536))
        if size > 65536:
            stream.seek(max(65536, size - 65536))
            digest.update(stream.read())
    return digest.hexdigest()


class DownloadSet:
    """A single logical result. Resolve only filenames bound by the exported launcher."""

    def __init__(self, folder, spec, full):
        self.name = spec["data"]
        self.paths = []
        seen = set()
        for name, size, signature, checksum in spec["parts"]:
            if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*[.]thplots", name)
                    or name.casefold() in seen or size < 1):
                raise ValueError("Invalid or duplicated download part.")
            seen.add(name.casefold())
            path = folder / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Missing {name}. Restore this part beside the launcher.")
            with path.open("rb") as stream:
                state = _identity(stream)
                if state[-1] != size or _signature(path) != signature:
                    raise ValueError(f"{name} differs from the original download. Restore this part.")
                if full:
                    print(f"Checking {name}", flush=True)
                    verify = hashlib.sha256()
                    while chunk := stream.read(4 << 20):
                        verify.update(chunk)
                    if verify.hexdigest() != checksum:
                        raise ValueError(f"{name} failed verification. Restore this part.")
                if state != _identity(stream):
                    raise ValueError(f"{name} changed during verification.")
            self.paths.append((path, state))
        if not self.paths or self.identity()[-1] != spec["size"]:
            raise ValueError("Incomplete download set.")

    def identity(self):
        states = []
        for path, expected in self.paths:
            with path.open("rb") as stream:
                if path.is_symlink() or _identity(stream) != expected:
                    raise ValueError(f"{path.name} changed. Restore the original download.")
            states.append(expected)
        return tuple(states) + (sum(s[-1] for s in states),)


def _state(source):
    if isinstance(source, DownloadSet):
        return source.identity()
    with source.open("rb") as f:
        return _identity(f)


def _range(source, state, start, count):
    """Stream one bounded logical range, even when it crosses a part boundary."""
    files = source.paths if isinstance(source, DownloadSet) else [(source, state)]
    for path, expected in files:
        if start >= expected[-1]:
            start -= expected[-1]
            continue
        size = min(expected[-1] - start, count)
        with path.open("rb") as stream:
            if path.is_symlink() or _identity(stream) != expected:
                raise ValueError(f"{path.name} changed during viewing.")
            stream.seek(start)
            while size:
                data = stream.read(min(size, 256 * 1024))
                if not data:
                    raise ValueError(f"Incomplete data in {path.name}.")
                size -= len(data)
                count -= len(data)
                yield data
        if not count:
            return
        start = 0
    raise ValueError("The results end before the requested report.")


def local_server(page, results, *, expected=None, digest=None):
    """Serve only the paired dashboard and bounded ranges of its own results."""
    path = results if isinstance(results, DownloadSet) else companion(None, results) if results is not None else None
    if path is None:
        raise ValueError("The matching indexed results are missing.")
    if _MARKER not in page or _POLICY not in page:
        raise ValueError("Restore the original dashboard with its matching launcher.")
    identity = _state(path)
    if expected is not None and expected != identity:
        raise ValueError('The results changed during opening. Reopen the original export.')
    size = identity[-1]
    if not size:
        raise ValueError(f"Empty results file at {path}")
    meta = json.dumps({"name": path.name, "size": size, "indexDigest": digest}).replace("<", r"\u003c").encode()
    # Only this temporary in-memory copy can make requests to its own origin.
    page = page.replace(_POLICY, _POLICY + b"; connect-src 'self'", 1)
    page = page.replace(_MARKER, b'<script type="application/json" id="localResults">'
                        + meta + b'</script>', 1)
    route = "/" + secrets.token_urlsafe(24) + "/"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, *args):
            pass  # Do not log the private URL or each plot read.

        def reply(self, status, count=0, media="application/octet-stream", span=None):
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(count))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            if span:
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {span}/{size}")
            self.end_headers()

        def do_GET(self):
            if self.headers.get("Host") != host:
                return self.reply(403)
            if self.path == route:
                self.reply(200, len(page), "text/html; charset=utf-8")
                self.wfile.write(page)
                return
            if self.path != route + "result":
                return self.reply(404)
            # A normal GET must never start a multi-gigabyte transfer.
            match = re.fullmatch(r"bytes=([0-9]{1,16})-([0-9]{1,16})", self.headers.get("Range", ""))
            if not match:
                return self.reply(416, span="*")
            start, last = map(int, match.groups())
            if not 0 <= start <= last < size:
                return self.reply(416, span="*")
            with closing(_range(path, identity, start, last + 1 - start)) as chunks:
                try:
                    initial = next(chunks)
                except OSError:
                    return self.reply(410)
                except ValueError:
                    return self.reply(409)
                self.reply(206, last + 1 - start, span=f"{start}-{last}")
                try:
                    self.wfile.write(initial)
                    for data in chunks:
                        self.wfile.write(data)
                except (OSError, ValueError):
                    # An interrupted transfer must never look like a complete range.
                    self.close_connection = True

        def handle(self):
            try:
                super().handle()
            except (ConnectionError, TimeoutError):
                pass  # Cancelling a read or closing the tab can drop the connection.

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host = f"127.0.0.1:{server.server_port}"
    server.url = f"http://{host}{route}"
    return server


def _serve_interactive(server):
    """Read ordinary console input even if a parent ignores Ctrl+C."""
    import threading

    # shutdown() must run in a thread other than serve_forever().
    worker = threading.Thread(target=server.serve_forever, args=(0.15,),
                              name="THAPPS local viewer", daemon=True)
    worker.start()
    try:
        while True:
            line = input("Press Enter here to stop the viewer. ")
            if line.strip().casefold() in ("", "q", "quit", "stop"):
                break
    finally:
        server.shutdown()
        worker.join()


def launch(page, results, *, expected=None, digest=None):
    """Keep the local server open until Enter or Ctrl+C in the terminal."""
    interactive = sys.stdin is not None and sys.stdin.isatty()
    with local_server(page, results, expected=expected, digest=digest) as server:
        label = results.name if isinstance(results, DownloadSet) else results
        print(f"Results  {label}  ({_state(results)[-1] / 2**30:.3f} GiB)")
        print("Keep this window open while viewing.")
        url = server.url
        print("Open on this computer", url, flush=True)
        try:
            webbrowser.open(url)
            if interactive:
                _serve_interactive(server)
            else:
                # Do not consume redirected input or quit on an empty pipe.
                print("No interactive console. Press Ctrl+C or stop the launcher to exit.", flush=True)
                server.serve_forever(poll_interval=0.25)
        except (KeyboardInterrupt, EOFError):
            print()
    print("Viewer stopped.", flush=True)


def open_dashboard(html):
    """Read the exported identity and use only its original sibling."""
    path = Path(html).expanduser().absolute()
    if path.suffix.lower() != ".html" or path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected the exported .html file at {path}")
    page = path.read_bytes()
    match = re.search(rb'<script id="model" type="application/octet-stream">([^<]+)</script>', page)
    try:
        history = json.loads(gzip.decompress(base64.b64decode(match[1], validate=True)))["history"]
    except (ValueError, KeyError, TypeError, OSError, EOFError) as exc:
        raise ValueError("Cannot read the saved dashboard identity. Restore the exported HTML.") from exc
    if history is None:
        webbrowser.open(path.as_uri())
        return
    plots = history.get("plots", {})
    if plots.get("file") != path.with_suffix(".thplots").name or not history.get("indexDigest"):
        raise ValueError("Restore the original dashboard filenames and use the supplied launcher.")
    spec = dict(page=path.name, sha=hashlib.sha256(page).hexdigest(),
                size=plots.get("bytes"), index=history["indexDigest"])
    _, file, identity = verify_bound(path.parent, spec)
    launch(page, file, expected=identity, digest=spec["index"])


def verify_bound(folder, spec, *, full=False):
    """Check the HTML and the short directory of one exact companion, never search."""
    import struct

    html = folder / spec["page"]
    if html.parent != folder or html.is_symlink() or not html.is_file():
        raise ValueError(f"Keep {html.name} beside this launcher.")
    page = html.read_bytes()
    if hashlib.sha256(page).hexdigest() != spec["sha"]:
        raise ValueError(f"{html.name} differs from the original dashboard. Restore its matching set.")
    file = DownloadSet(folder, spec, full) if "parts" in spec else companion(html)
    if file is None:
        raise ValueError(f"Keep {html.with_suffix('.thplots').name} beside {html.name}.")
    identity = _state(file)
    size = identity[-1]
    magic = b"THPLOT1\n"
    error = f"{file.name} is incomplete or belongs to a different export. Restore its matching set."

    def fetch(start, count):
        return b"".join(_range(file, identity, start, count))

    if size != spec["size"] or size < 52 or fetch(0, 8) != magic:
        raise ValueError(error)
    digest, length, tag = struct.unpack("<32sI8s", fetch(size - 44, 44))
    if (tag != magic or digest.hex() != spec["index"]
            or not 0 < length <= min(size-52, 64 << 20)):
        raise ValueError(error)
    if hashlib.sha256(fetch(size - 44 - length, length)).digest() != digest or _state(file) != identity:
        raise ValueError(error)
    return page, file, identity


def open_bound(spec):
    """Entry point in each exported .viewer.pyz. No paths are read from the command line."""
    parser = argparse.ArgumentParser(description="Open the matching THAPPS results locally.")
    parser.add_argument("--check", action="store_true", help="Check this pair and exit")
    args = parser.parse_args()
    try:
        page, file, identity = verify_bound(Path(sys.argv[0]).resolve().parent, spec, full=args.check)
        print(f"Verified {spec['page']} and {file.name} | index {spec['index'][:12]}", flush=True)
        if not args.check:
            launch(page, file, expected=identity, digest=spec["index"])
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Unable to open this dashboard. {exc}\n")


# End of portable dashboard launcher
# The exporter also uses the simulation package and its plotting dependencies.
import csv
import math
import shutil
import struct
import time
from collections import defaultdict
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import numpy as np
import pandas as pd

from .results import KPA_PER_METRE, MAGIC, data_directory, place_new

# ==========================================================================
# Create the opening files
# ==========================================================================


def opener_paths(html):
    """The launchers are siblings of the HTML and the data."""
    page = Path(html)
    return (page.with_name(f"Open {page.stem}.cmd"), page.with_suffix(".viewer.pyz"))


def project_shortcut(html, *, indexed):
    """Return the path and bytes of the Windows entry point outside the portable viewer."""
    page = Path(html)
    if page.parent.name != "dashboard" or any(c in page.name for c in '"\r\n\x00'):
        raise ValueError("Choose a valid HTML filename in the project's dashboard folder.")
    name = opener_paths(page)[0].name if indexed else page.name
    # Quote the path on every use. Never expand a batch command twice with CALL.
    target = '%~dp0dashboard\\' + name.replace('%', '%%')
    lines = ["@echo off", "setlocal DisableDelayedExpansion", "chcp 65001 >nul",
             f'if not exist "{target}" goto missing',
             f'"{target}"' if indexed else f'start "" "{target}"',
             "exit /b %errorlevel%", ":missing",
             "echo Restore the matching dashboard folder beside this shortcut.",
             "pause", "exit /b 1"]
    path = page.parent.parent / f"Open {page.stem} dashboard.cmd"
    return path, ("\r\n".join(lines) + "\r\n").encode("utf-8")


def project_opener(html):
    """Publish the shortcut last. A standalone dashboard folder still works on its own."""
    page = Path(html)
    cmd, app = opener_paths(page)
    indexed = page.with_suffix(".thplots").is_file()
    if not page.is_file() or any(p.is_file() != indexed for p in (cmd, app)):
        raise ValueError("The dashboard export is incomplete.")
    shortcut, content = project_shortcut(page, indexed=indexed)
    with TemporaryDirectory(dir=page.parent) as temp:
        stage = Path(temp)
        (stage / shortcut.name).write_bytes(content)
        place_new(stage, [shortcut])
    if os.name == "nt":
        return shortcut
    return app if indexed else page


def windows_command(archive_name, interpreter=None, profile=None):
    """Use the Python that made the export on Windows. All data paths are relative."""
    # The file name is quoted, even in folders containing spaces, ! or &.
    # Never insert a model label or an input path into a command line.
    def escape(value):
        if any(ch in value for ch in '"\r\n\x00'):
            raise ValueError("Choose a dashboard filename without quotes or line breaks.")
        return value.replace("%", "%%")

    body = ["@echo off", "setlocal DisableDelayedExpansion", "chcp 65001 >nul",
            'set "viewer=%~dp0' + escape(archive_name) + '"']
    if interpreter:
        binary = escape(interpreter)
        if profile and binary.casefold().startswith(escape(profile).casefold() + "\\"):
            binary = "%USERPROFILE%" + binary[len(escape(profile)):]
        body += [f'if not exist "{binary}" goto fallback',
                 f'"{binary}" -I -B -u "%viewer%"', "goto done", ":fallback"]
    body += ['"%SystemRoot%\\System32\\where.exe" py.exe >nul 2>&1',
             'if errorlevel 1 goto python',
             'py.exe -3 -I -B -u "%viewer%"', "goto done", ":python",
             'python.exe -I -B -u "%viewer%"', ":done",
             "if errorlevel 1 pause", "endlocal"]
    return ("\r\n".join(body) + "\r\n").encode("utf-8")


def write_openers(html, page, length, index_digest, *, download=None):
    """Create a small, movable Python launcher and its Windows shortcut in staging."""
    from zipfile import ZipFile, ZIP_DEFLATED, ZipInfo

    cmd, app = opener_paths(html)
    # The packaged launcher needs only Python’s standard library.
    source, marker, _ = __spec__.loader.get_data(__file__).partition(
        b"\n# End of portable dashboard launcher"
    )
    if not marker:
        raise RuntimeError("Cannot find the portable dashboard launcher in the installed package.")
    source = source.rstrip() + b"\n"
    spec = {"page": Path(html).name, "sha": hashlib.sha256(page).hexdigest(),
            "size": length, "index": index_digest}
    if download:
        spec.update(data=download[0], parts=download[1])
    with ZipFile(app, "x", compression=ZIP_DEFLATED) as bundle:
        bundle.writestr(ZipInfo("dashboard.py"), source, compress_type=ZIP_DEFLATED)
        entry = "from dashboard import open_bound\nopen_bound(" + ascii(spec) + ")\n"
        bundle.writestr(ZipInfo("__main__.py"), entry, compress_type=ZIP_DEFLATED)
    with cmd.open("xb") as out:
        out.write(windows_command(app.name, sys.executable if os.name == "nt" and not download else None,
                                  os.environ.get("USERPROFILE")))
    return cmd, app

# ==========================================================================
# Verify and share a dashboard
# ==========================================================================


MAX_PART = 2000 * 1024**2
CHUNK = 4 * 1024**2


def _require_share(ok, reason):
    if not ok:
        raise ValueError(reason)


def inspect_pair(page, stream):
    """Read the directory only. A data slice is checked when it is read."""
    match = re.search(rb'id="model" type="application/octet-stream">([^<]+)</script>', page)
    _require_share(match and _MARKER in page and _POLICY in page and b"async function requireResults(" in page,
            "Use the current dashboard HTML, without a web address already attached.")
    model = json.loads(gzip.decompress(base64.b64decode(match[1], validate=True)))
    descriptor = model.get("history")
    _require_share(descriptor and descriptor.get("source"), "This HTML has no indexed companion.")
    size = stream.seek(0, os.SEEK_END)
    _require_share(size >= 52, "Missing result directory.")
    stream.seek(0)
    _require_share(stream.read(8) == MAGIC, "Choose an indexed result file.")
    stream.seek(size - 44)
    checksum, length, tag = struct.unpack("<32sI8s", stream.read(44))
    _require_share(tag == MAGIC and 0 < length <= min(size-52, 64 << 20), "Invalid result footer.")
    stream.seek(size-44-length)
    packed = stream.read(length)
    _require_share(hashlib.sha256(packed).digest() == checksum, "Damaged result directory.")
    data = json.loads(packed)
    _require_share(data["format"] == 2 and data["source"] == descriptor["source"]
            and data["block"] == descriptor["block"]
            and descriptor.get("indexDigest") == checksum.hex()
            and descriptor.get("plots", {}).get("bytes") == size
            and descriptor["plots"].get("file") == Path(stream.name).name
            and data["n"] == math.ceil(model["surface"]["duration"] / model.get("reportStepS", 1)) + 1,
            "Results belong to another dashboard.")
    _require_share(len(data["maps"]) == math.ceil(data["n"]/data["block"])
            and len(data["raw"]) == math.ceil(data["n"]/data["tile"])
            and len(data["bands"]) == math.ceil(data["n"]/data["span"])
            and all(isinstance(x, int) and 32 < x < 2**31 for x in data["sizes"])
            and sum(data["sizes"]) + 52 + length == size, "Inconsistent directory.")
    return data, size, checksum.hex()


def install_local(page, results):
    """Install openers next to an existing, verified file. No copy of the history."""
    path = Path(results).absolute()
    if path.suffix.lower() != ".thplots" or path.is_symlink() or not path.is_file():
        raise ValueError("Choose a single local results file.")
    with path.open("rb") as f:
        _, size, digest = inspect_pair(page, f)
    html = path.with_suffix(".html")
    cmd, app = opener_paths(html)
    targets = [html, app, cmd]
    with TemporaryDirectory(dir=html.parent) as temp:
        stage = Path(temp)
        (stage / html.name).write_bytes(page)
        write_openers(stage / html.name, page, size, digest)
        new = []
        for p in targets:
            if not os.path.lexists(p):
                new.append(p)
            elif (p.is_symlink() or not p.is_file() or p.stat().st_size > max(len(page), 1<<20)
                  or p.read_bytes() != (stage / p.name).read_bytes()):
                raise FileExistsError(f"Keeping the existing {p}. Choose another location or open the ZIP directly.")
        place_new(stage, new)
    return cmd, app


def partition(size, cap=MAX_PART):
    """Balance the parts, keeping every asset strictly under 2 GiB."""
    _require_share(0 < cap < 2**31 and 0 < size <= cap*990, "Check the part size or total size.")
    count = (size + cap-1)//cap
    width, extra = divmod(size, count)
    return [width + int(i < extra) for i in range(count)]


def web_copy(page, url, size, index_digest, filename):
    """Allow one public HTTPS data origin only. Reject tokens and signed links."""
    u = urlsplit(url)
    _require_share(url.isascii() and re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?/[a-zA-Z0-9_./~%+-]+", url)
            and u.hostname and u.username is None and u.port != 0 and u.path != "/"
            and not re.search(r"%(?![0-9a-fA-F]{2})", u.path),
            "Use a direct public HTTPS file URL without credentials, a query or a fragment.")
    _require_share(_MARKER in page and _POLICY in page, "Missing dashboard markers.")
    config = json.dumps(dict(name=filename, webURL=url, size=size, indexDigest=index_digest))
    tag = b'<script type="application/json" id="webResults">' + config.replace("<", r"\u003c").encode() + b"</script>"
    return page.replace(_POLICY, _POLICY + b"; connect-src https://" + u.netloc.encode(), 1).replace(_MARKER, tag, 1)


def _copy_verified(stream, dest, sizes, names, lengths, note):
    """Check every input piece while splitting, then read back each part."""
    sums = {}
    total, step, started = sum(lengths), 64*1024**2, time.monotonic()

    def progress(phase, n):
        nonlocal step
        elapsed = time.monotonic()-started
        if n == total or n >= step:
            done = n if phase == "Writing" else total+n
            eta = elapsed*(2*total-done)/max(1, done)
            note(f"{phase} {n/2**30:.2f}/{total/2**30:.2f} GiB | ETA {eta/60:.1f} min | "
                 f"free {shutil.disk_usage(dest).free/2**30:.2f} GiB")
            step = n + 256*1024**2

    def segments():
        stream.seek(0)
        yield stream.read(8)
        for number, length in enumerate(sizes, 1):
            digest = stream.read(32)
            yield digest
            check = hashlib.sha256()
            left = length-32
            while left:
                buf = stream.read(min(left, CHUNK))
                _require_share(buf, "Unexpected end of data.")
                left -= len(buf)
                check.update(buf)
                yield buf
            _require_share(check.digest() == digest, f"Damaged source slice {number}. No set was published.")
        while buf := stream.read(CHUNK):
            yield buf

    chunks = iter(segments())
    buf = memoryview(b"")
    written = 0
    for name, length in zip(names, lengths):
        check = hashlib.sha256()
        left = length
        with (dest/name).open("xb", buffering=CHUNK) as f:
            while left:
                if not buf:
                    buf = memoryview(next(chunks, b""))
                _require_share(buf, "Incomplete source file.")
                size = min(left, len(buf))
                f.write(buf[:size])
                check.update(buf[:size])
                buf = buf[size:]
                written += size
                left -= size
                if written >= step or written == total:
                    progress("Writing", written)
            f.flush()
            os.fsync(f.fileno())
        sums[name] = check.hexdigest()
    _require_share(not buf and next(chunks, None) is None, "Unexpected source size.")
    step = 64*1024**2
    done = 0
    for name, length in zip(names, lengths):
        with (dest/name).open("rb") as f:
            check = hashlib.sha256()
            while buf := f.read(CHUNK):
                check.update(buf)
                done += len(buf)
                if done >= step or done == total:
                    progress("Checking", done)
            _require_share(f.tell() == length and check.hexdigest() == sums[name], "Read-back failed for " + name)
    return sums


def share_dashboard(page, results, *, parts=None, web_url=None, output=None, note=print,
                    cap=MAX_PART, reserve=2*1024**3, notices=None):
    """Inspect, split or attach an explicit web URL. Never change an existing file."""
    path = Path(results)
    _require_share(path.suffix.lower() == ".thplots" and not path.is_symlink() and path.is_file(),
            "Choose the original, complete .thplots file.")
    _require_share((web_url is None) == (output is None) and not (web_url and parts),
            "Choose --parts FOLDER or both --web-url URL and --output FILE.")
    with path.open("rb", buffering=CHUNK) as stream:
        original = _identity(stream)
        data, size, index_digest = inspect_pair(page, stream)
        lengths = partition(size, cap)
        note(f"Matched {data['n']:,} reports | {size:,} bytes | {len(lengths)} data file(s) | "
             f"largest {max(lengths)/1024**2:.2f} MiB")
        if web_url is not None:
            out = Path(output)
            _require_share(out.suffix.lower() == ".html", "Choose an unused .html path.")
            body = web_copy(page, web_url, size, index_digest, path.name)
            with out.open("xb") as f:
                f.write(body)
            note(f"Prepared {out} | web host still needs a browser test. Nothing uploaded.")
            return out
        if parts is None:
            note("CHECK PASSED | matching index | no data copied or uploaded")
            return
        target = Path(parts).absolute()
        _require_share(not os.path.lexists(target) and target.parent.is_dir(),
                "Choose a new folder under an existing directory.")
        stem = path.stem
        _require_share(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", stem),
                "Use a simple filename with letters, numbers, dashes or underscores.")
        width = max(2, len(str(len(lengths))))
        names = [f"{stem}-{index_digest[:12]}.part{i+1:0{width}}of{len(lengths):0{width}}.thplots"
                 for i in range(len(lengths))] if len(lengths) > 1 else [path.name]
        notices = notices or {}
        _require_share(set(notices) <= {"LICENSE.txt", "CC-BY-4.0.txt", "CREDIT.txt"},
                "Unexpected notice filename.")
        html = stem + ".html"
        required = size + len(page) + sum(map(len, notices.values())) + reserve + 1024**2
        _require_share(shutil.disk_usage(target.parent).free >= required,
                "Insufficient space for a second copy and free-space reserve. Choose another drive.")
        with TemporaryDirectory(dir=target.parent, prefix=".dashboard-") as temp:
            dest = Path(temp)/"ready"
            dest.mkdir()
            sums = _copy_verified(stream, dest, data["sizes"], names, lengths, note)
            _require_share(_identity(stream) == original, "The source changed during the copy.")
            manifest = [(name, length, _signature(dest / name), sums[name])
                        for name, length in zip(names, lengths)]
            instructions = ("Keep all downloaded files in a single folder with their original names.\n"
                            "Python 3.11 or newer is sufficient. No THAPPS installation is needed.\n"
                            "Keep the terminal open while viewing. Press Enter there to finish.\n"
                            "The launcher reads each part in place.\n")
            (dest / html).write_bytes(page)
            sums[html] = hashlib.sha256(page).hexdigest()
            cmd, app = write_openers(dest / html, page, size, index_digest, download=(path.name, manifest))
            for opener in (cmd, app):
                sums[opener.name] = hashlib.sha256(opener.read_bytes()).hexdigest()
            verify_bound(dest, dict(page=html, sha=sums[html], size=size, index=index_digest,
                                    parts=manifest, data=path.name))
            instructions += (f"\n{Path(html).stem}\nWindows     Double-click {cmd.name}\n"
                             f'Any platform     python "{app.name}"\n'
                             f'Verify every part     python "{app.name}" --check\n')
            (dest/"HOW_TO_OPEN.txt").write_text(instructions, encoding="utf-8")
            sums["HOW_TO_OPEN.txt"] = hashlib.sha256((dest/"HOW_TO_OPEN.txt").read_bytes()).hexdigest()
            for label, content in notices.items():
                (dest/label).write_bytes(content)
                sums[label] = hashlib.sha256(content).hexdigest()
            (dest/"SHA256SUMS.txt").write_text("".join(f"{v}  {k}\n" for k, v in sums.items()),
                                               encoding="utf-8")
            _require_share(not os.path.lexists(target), "Destination appeared during the copy.")
            dest.rename(target)
        note(f"VERIFIED | {len(names)} data file(s) | {size:,} bytes | {target} | nothing uploaded")
        return target


# ==========================================================================
# Dashboard geometry and indicator layers
# ==========================================================================

METRICS = {
    "temperature": dict(
        label="Maximum bulk temperature · all physical links",
        unit="°C",
        field="T_max_C",
        time="T_max_time_s",
        scale=1,
    ),
    "domain": dict(
        label="Network classification",
        unit="",
        field="domain",
        time=None,
        scale=1,
        categorical=True,
        categories=[
            dict(label="Cold distribution", color="#1674cc"),
            dict(label="Hot distribution", color="#db343b"),
            dict(label="Production", color="#68717b"),
            dict(label="Circulation return", color="#a2a8ae"),
        ],
    ),
    "age": dict(
        label="Maximum link-mean water age",
        unit="h",
        field="water_age_mean_max_s",
        time="water_age_mean_max_time_s",
        scale=3600,
    ),
    "wall": dict(
        label="TWPE · fixed-link exposure",
        unit="equivalent h",
        field="TWPE_s",
        time=None,
        scale=3600,
    ),
    "bulkD": dict(
        label="TWBE · distribution-referenced history",
        unit="equivalent h",
        field="D_peak_TWBE_D_s",
        time="D_peak_time_s",
        scale=3600,
    ),
    "bulkSrc": dict(
        label="TWBE · source-referenced history",
        unit="equivalent h",
        field="src_peak_TWBE_src_s",
        time="src_peak_time_s",
        scale=3600,
    ),
    "lrD": dict(field="D_peak_TLRP_D_log10", scale=1),
    "lrFullD": dict(field="D_peak_TLRP_full_log10", scale=1),
    "lrSrc": dict(field="src_peak_TLRP_D_log10", scale=1),
    "lrFullSrc": dict(field="src_peak_TLRP_full_log10", scale=1),
}


@dataclass
class Case:
    label: str
    run: Path
    inp: Path
    geometry: Path | None = None
    equipment: Path | None = None
    map_units_per_metre: float | None = None
    radial: bool = False


def number(value):
    if value in ("", None):
        return None
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Nonfinite map value.")
    return result


def _pipe_points(start, end, vertices):
    """Interpolate unmeasured vertex elevations along the drawn plan distance."""
    if not vertices:
        return [start, end]
    plan = [start[:2], *vertices, end[:2]]
    distances = [0.0]
    for a, b in zip(plan, plan[1:]):
        distances.append(distances[-1] + math.dist(a, b))
    points = [start]
    for i, (x, y) in enumerate(vertices, 1):
        fraction = distances[i] / distances[-1] if distances[-1] else i / (len(plan) - 1)
        points.append([x, y, start[2] + fraction * (end[2] - start[2])])
    return [*points, end]


def _inp_geometry(path, *, allow_schematic=False):
    # Read geometry only; no hydraulic solve, roughness validation or rewriting.
    from types import SimpleNamespace

    sections = {}
    section = ""
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = line.split(";", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            section = line.upper()
            sections.setdefault(section, [])
        else:
            sections.setdefault(section, []).append(line.split())
    units = next(
        (r[1].upper() for r in sections.get("[OPTIONS]", []) if r[0].upper() == "UNITS"), "GPM"
    )
    if units not in {"CFS", "GPM", "MGD", "IMGD", "AFD", "LPS", "LPM", "MLD", "CMH", "CMD", "CMS"}:
        raise ValueError("Unknown INP flow units.")
    metric = units in {"LPS", "LPM", "MLD", "CMH", "CMD", "CMS"}
    length_scale = 1.0 if metric else 0.3048
    diameter_scale = 0.001 if metric else 0.0254
    xy = {r[0]: (float(r[1]), float(r[2])) for r in sections.get("[COORDINATES]", [])}
    ids = [row[0] for key in ("[JUNCTIONS]", "[TANKS]", "[RESERVOIRS]") for row in sections.get(key, [])]
    schematic = allow_schematic and (not set(ids) <= xy.keys() or len(set(xy.values())) <= 1)
    if schematic:
        # A labelled topology view is useful even for an INP with no drawing.
        import networkx as nx
        graph = nx.Graph()
        graph.add_nodes_from(ids)
        for key in ("[PIPES]", "[PUMPS]", "[VALVES]"):
            graph.add_edges_from((r[1], r[2]) for r in sections.get(key, []))
        xy = nx.spring_layout(graph, seed=17, scale=max(10, math.sqrt(len(ids))), iterations=30)
        sections["[VERTICES]"] = []
    nodes = {}
    for key in ["[JUNCTIONS]", "[TANKS]", "[RESERVOIRS]"]:
        for r in sections.get(key, []):
            if r[0] not in xy:
                raise ValueError("INP node lacks map coordinates: " + r[0])
            kw = {} if key == "[RESERVOIRS]" else {"elevation": float(r[1]) * length_scale}
            nodes[r[0]] = SimpleNamespace(coordinates=xy[r[0]], **kw)
    vertices = {}
    for r in sections.get("[VERTICES]", []):
        vertices.setdefault(r[0], []).append((float(r[1]), float(r[2])))
    links = {
        r[0]: SimpleNamespace(
            start_node_name=r[1],
            end_node_name=r[2],
            length=float(r[3]) * length_scale,
            diameter=float(r[4]) * diameter_scale,
            vertices=vertices.get(r[0], []),
        )
        for r in sections.get("[PIPES]", [])
    }
    pumps = [
        (r[0], SimpleNamespace(start_node_name=r[1], end_node_name=r[2]))
        for r in sections.get("[PUMPS]", [])
    ]
    ports = {r[0] for r in sections.get("[VALVES]", [])}
    mixer_nodes = {name for name in nodes if "VH_" + name in ports and "VC_" + name in ports}
    return SimpleNamespace(
        mixer_nodes=mixer_nodes, schematic=schematic,
        nodes=lambda: list(nodes.items()),
        get_link=lambda name: links[name],
        pipe_ids=set(links),
        pumps=lambda: pumps,
    )


# Cumulative layers mark the last contributing report. Peak layers mark
# the first one-second interval that reaches the maximum mean rate.
RADIAL_LAYERS = {
    "heatGross": (
        "Cumulative gross radial exchange",
        "Q_gross_kWh_per_m",
        "Q_gross_last_exchange_s",
    ),
    "heatIn": ("Cumulative radial heat gain", "Q_in_kWh_per_m", "Q_in_last_gain_s"),
    "heatOut": ("Cumulative radial heat loss", "Q_out_kWh_per_m", "Q_out_last_loss_s"),
    "heatPeakGross": ("Peak gross radial exchange rate", "peak_gross_W_per_m", "peak_gross_time_s"),
    "heatPeakIn": ("Peak radial heat gain rate", "peak_gain_W_per_m", "peak_gain_time_s"),
    "heatPeakOut": ("Peak radial heat loss rate", "peak_loss_W_per_m", "peak_loss_time_s"),
}


def _add_radial_layers(run, label, links, duration, *, reduced=None):
    """Read one-second heat chunks and retain the original per-link totals and peaks."""
    from .heat_loss import reduce_radial

    lengths = {link["id"]: link["length_m"] for link in links if link["kind"] == "pipe"}
    if reduced is None:
        reduced = reduce_radial(run, label, lengths, duration)
    if set(reduced.index) != set(lengths):
        raise ValueError("The radial energy summary and map cover different pipes.")
    rows = reduced.to_dict("index")
    for link in links:
        row = rows.get(link["id"])
        for key, (_, field, time_key) in RADIAL_LAYERS.items():
            link["values"][key] = None if row is None else float(row[field])
            stamp = row[time_key] if row is not None else None
            link["times"][key] = None if pd.isna(stamp) else int(stamp)


def _map_headline(links, summary):
    """Report full-domain maxima and verify them against the recorded values."""
    headline = {}
    for side, domain in [("cold", "cold_water_distribution"), ("hot", "hot_water_distribution")]:
        for kind, key in [("TWPE", "wall"), ("TWBE", "bulkD")]:
            values = (link["values"][key] for link in links if link["domain"] == domain)
            headline[kind + "_" + side] = max((v for v in values if v is not None), default=None)
    for key in ("TWPE_cold", "TWPE_hot", "TWBE_cold", "TWBE_hot"):
        field = key + "_max_s"
        if field in summary and key in headline:
            reported, value = summary[field], headline[key]
            if (reported is None) != (value is None) or (
                value is not None and not math.isclose(value * 3600, reported, abs_tol=1e-8)
            ):
                raise ValueError(f"{field}: per-link values disagree with the indicator summary.")
    return headline


def load_case(spec, *, reports_only=False, allow_schematic=False):
    """Read a completed case and check the map against its run and dimensions."""
    run = data_directory(spec.run)
    inp = Path(spec.inp)
    record = json.loads((run / "run_summary.json").read_text(encoding="utf-8"))
    if reports_only:
        summary = dict(duration_s=record["metadata"]["duration_s"], complete=True)
    else:
        summary = json.loads((run / "indicators/indicator_summary.json").read_text(encoding="utf-8"))
    if not summary["complete"] or not record.get("metadata", {}).get("complete", False):
        raise ValueError("Spatial maxima require completed runs.")
    for field in ("duration_s", "report_frames"):
        saved = record.get("summary", {}).get(field)
        if saved is not None and field in summary and saved != summary[field]:
            raise ValueError(f"{field}: the indicator and hydraulic reports differ.")
    original = record.get("coupled", {}).get("indicators")
    if not reports_only and original and original != summary:
        raise ValueError("The saved indicator summary differs from the completed run.")
    digest = hashlib.sha256(inp.read_bytes()).hexdigest()
    expected = record.get("metadata", {}).get("input_files", {}).get("inp", {}).get("sha256")
    if expected and expected != digest:
        raise ValueError("INP does not match saved run: " + spec.label)
    metadata = record.get("metadata", {})
    unit = float(
        metadata.get("map_units_per_metre", 1)
        if spec.map_units_per_metre is None
        else spec.map_units_per_metre
    )
    if not math.isfinite(unit) or unit <= 0:
        raise ValueError("Map units per metre must be positive.")
    wn = _inp_geometry(inp, allow_schematic=allow_schematic)
    geo = json.loads(Path(spec.geometry).read_text(encoding="utf-8")) if spec.geometry else {}
    equipment = (
        json.loads(Path(spec.equipment).read_text(encoding="utf-8")) if spec.equipment else {}
    )
    node_meta = {n["ID"]: n for n in geo.get("nodes", [])}
    link_meta = {l["ID"]: l for l in geo.get("links", [])}
    fixtures = record.get("coupled", {}).get("fixture_ids", metadata.get("fixture_ids", []))
    demand = set(fixtures) | set(equipment.get("demand_nodes", []))
    tmvs = set(equipment.get("tmv_nodes", wn.mixer_nodes))
    nodes = {}
    for name, node in wn.nodes():
        m = node_meta.get(name, {})
        x, y = [v / unit for v in node.coordinates]
        z = float(getattr(node, "elevation", m.get("z_m", 0)))
        if m and any(abs(v - m[k]) > 1e-6 for v, k in [(x, "x_m"), (y, "y_m"), (z, "z_m")]):
            raise ValueError("Geometry/INP node mismatch: " + name)
        role = m.get("role", "tmv" if name in tmvs else "demand" if name in demand else "junction")
        nodes[name] = dict(
            id=name, x=x, y=y, z=z, role=role, group=m.get("group"), label=m.get("label", name)
        )
    if reports_only:
        rows = _physical_rows(wn, metadata)
    else:
        with (run / "indicators/indicator_pipe_map.csv").open(newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    if len({r["ID"] for r in rows}) != len(rows):
        raise ValueError("Duplicate physical metric IDs.")
    links = []
    expected_pipes = record.get("summary", {}).get("ordinary_pipes")
    if (
        expected_pipes is not None
        and rows
        and "thermal_kind" in rows[0]
        and sum(r["thermal_kind"] == "pipe" for r in rows) != expected_pipes
    ):
        raise ValueError("The pipe map does not cover the saved ordinary pipes.")
    if {r["ID"] for r in rows} - wn.pipe_ids:
        raise ValueError("The pipe map references an unknown INP pipe.")
    location_count = sum(r.get("TLRP_location_log10") not in ("", None) for r in rows)
    if 0 < location_count < len(rows):
        raise ValueError("The map contains a partial fixed-location TLRP record.")
    has_location = bool(location_count)
    for r in rows:
        name = r["ID"]
        link = wn.get_link(name)
        m = link_meta.get(name, {})
        if not math.isclose(
            float(r["length_m"]), link.length, abs_tol=1e-7, rel_tol=0
        ) or not math.isclose(
            float(r["internal_diameter_m"]), link.diameter, abs_tol=1e-7, rel_tol=0
        ):
            raise ValueError("Metric/INP dimensions differ: " + name)
        a, b = nodes[link.start_node_name], nodes[link.end_node_name]
        points = _pipe_points(
            [a[k] for k in "xyz"],
            [b[k] for k in "xyz"],
            [(x / unit, y / unit) for x, y in link.vertices],
        )
        values = {}
        for key, met in METRICS.items():
            if key != "domain":
                value = number(r.get(met["field"]))
                values[key] = None if value is None else value / met["scale"]
        values["domain"] = [
            "cold_water_distribution",
            "hot_water_distribution",
            "production",
            "circulation_return",
        ].index(r["domain"]) if r["domain"] is not None else None
        times = {
            k: number(r.get(met.get("time"))) if met.get("time") else summary["duration_s"]
            for k, met in METRICS.items()
        }
        if values["temperature"] is None:
            values["temperature"] = number(r.get("T_CW_max_C"))
            times["temperature"] = number(r.get("T_CW_max_time_s"))
        if has_location:
            values["fixedTreatment"] = float(r["TLRP_location_log10"])
            times["fixedTreatment"] = number(r.get("TLRP_location_first_max_time_s"))
        links.append(
            dict(
                id=name,
                a=a["id"],
                b=b["id"],
                points=points,
                length_m=link.length,
                diameter_mm=link.diameter * 1000,
                domain=r["domain"],
                recorded_domain=r["domain"],
                route=m.get("route", ""),
                group=m.get("group"),
                kind=r.get("thermal_kind") or m.get("element_type", "pipe"),
                values=values,
                times=times,
                paired_minimum_at_peak={
                    "bulkD": number(r.get("D_peak_TWBE_D_min_at_peak_s")),
                    "bulkSrc": number(r.get("src_peak_TWBE_src_min_at_peak_s")),
                },
                paired_at_peak={
                    "bulkD": dict(alternative_s=number(r.get("D_peak_TWBE_src_s"))),
                    "bulkSrc": dict(alternative_s=number(r.get("src_peak_TWBE_D_s"))),
                },
            )
        )
    fixed = run / "indicators/fixed_location_treatment.json"
    if not reports_only and fixed.exists():
        saved = json.loads(fixed.read_text(encoding="utf-8"))
        metric_hash = hashlib.sha256(
            (run / "indicators/indicator_pipe_map.csv").read_bytes()
        ).hexdigest()
        if (
            saved.get("indicator_map_sha256") != metric_hash
            or saved.get("inp_sha256") != digest
            or saved.get("duration_s") != summary["duration_s"]
            or set(saved["values"]) != {l["id"] for l in links}
        ):
            raise ValueError("Fixed-link treatment does not match the saved run.")
        for l in links:
            point = saved["values"][l["id"]]
            if not has_location:
                l["values"]["fixedTreatment"] = float(point["value"])
                l["times"]["fixedTreatment"] = float(point["first_max_time_s"])
            if "temperature_max_C" in point:
                l["values"]["temperature"] = float(point["temperature_max_C"])
                l["times"]["temperature"] = float(point["temperature_max_time_s"])
    for link in links:
        for key, time in link["times"].items():
            if time is not None and not 0 <= time <= summary["duration_s"]:
                raise ValueError(f"{link['id']}: {key} time falls outside the run.")
    if spec.radial:
        _add_radial_layers(run, spec.label, links, summary["duration_s"])
    headline = {} if reports_only else _map_headline(links, summary)
    pumps = []
    for name, pump in wn.pumps():
        a, b = nodes[pump.start_node_name], nodes[pump.end_node_name]
        pumps.append(dict(id=name, point=[(a[k] + b[k]) / 2 for k in ["x", "y", "z"]]))
    from .inputs import describe_heaters

    descriptions = describe_heaters(
        [
            dict(
                ID=l["id"],
                from_node=l["a"],
                to_node=l["b"],
                length_m=l["length_m"],
                diameter_m=l["diameter_mm"] / 1000,
            )
            for l in links
            if l["kind"] == "heater"
        ],
        {n: [d[k] for k in ["x", "y", "z"]] for n, d in nodes.items()},
        allow_flat_legacy=True,
    )
    tanks = equipment.get("tanks", descriptions)
    for tank in tanks:
        if (
            not all(math.isfinite(float(tank[k])) for k in ["x", "y", "z0", "z1", "radius_m"])
            or tank["radius_m"] <= 0
            or tank["z1"] <= tank["z0"]
        ):
            raise ValueError("Invalid physical tank envelope.")
        tank.setdefault(
            "envelope_basis",
            "Explicit physical envelope metadata; independent of equivalent storage diameter.",
        )
    return (
        dict(
            label=str(spec.label) + (" · Schematic layout" if wn.schematic else ""),
            nodes=list(nodes.values()),
            links=links,
            pumps=pumps,
            tanks=tanks,
            heaters=descriptions,
            headline=headline,
        ),
        summary,
        dict(
            inp_sha256=digest,
            inp_hash_matches_run=True if expected else None,
            metric_rows=len(rows),
            dimensions_checked=True,
            geometry_checked=bool(geo),
            map_units_per_metre=unit,
        ),
    )


# ==========================================================================
# Offline network dashboard and indexed history
# ==========================================================================

def _device_connections(inp, model):
    """Read INP incidence independently of node layout and link direction."""
    sections = {}
    section = None
    for raw in inp.read_text(encoding="utf-8-sig").splitlines():
        line = raw.split(";")[0].strip()
        if line.startswith("["):
            section = line.upper().strip("[] ")
            sections[section] = []
        elif line and section:
            sections[section].append(line.split())
    ends = {}
    adj = defaultdict(list)
    for section in ("PIPES", "PUMPS", "VALVES"):
        for key, a, b, *_ in sections.get(section, []):
            adj[a].append(key)
            adj[b].append(key)
            ends[key] = (a, b)
    physical = {l["id"] for l in model["links"]}

    def upstream(valve):
        # The FCV outlet can connect through a separate pipe before mixing.
        node = ends[valve][0]
        previous = valve
        visited = set()
        while node not in visited:
            visited.add(node)
            choices = [k for k in adj[node] if k != previous]
            if len(choices) != 1:
                raise ValueError("Ambiguous inlet for " + valve)
            previous = choices[0]
            if previous in physical:
                return previous
            a, b = ends[previous]
            node = a if b == node else b
        raise ValueError("Cycle in accessory chain for " + valve)

    sources = {row[0] for row in sections.get("RESERVOIRS", [])}
    visible = {n["id"] for n in model["nodes"]}
    for source in list(sources):
        if source not in visible:
            for k in adj[source]:
                if k not in physical:
                    sources.update(ends[k])
    for n in model["nodes"]:
        if n["id"] in sources:
            n["role"] = "source"
    cvs = {row[0] for row in sections.get("PIPES", []) if "CV" in [s.upper() for s in row[3:]]}
    for l in model["links"]:
        l["checkValve"] = l["id"] in cvs
    return upstream, {
        key: kind.upper() for key, a, b, diam, kind, *_ in sections.get("VALVES", [])
    }


def _device_reports(read, model, times, upstream, valve_types):
    """Use the TMV keys exactly as stored. The FCV inlet mapping is the THAPPS convention."""
    flow = read("Link Flow (L_min)")
    states = (
        read("Link Status")
        if (
            valve_types or model["pumps"] or any(link.get("checkValve") for link in model["links"])
        )
        else pd.DataFrame()
    )
    pumps = [p["id"] for p in model["pumps"]]
    tmv_names = set()
    tmv_names.update(
        v[3:] for v in valve_types if v.startswith("VH_") and "VC_" + v[3:] in valve_types
    )
    order = []
    if tmv_names:
        tm = read("TMV History (SI)")
        keys = tm.index.get_level_values(1).unique().tolist()
        if not set(keys) >= tmv_names:
            raise ValueError("Missing TMV histories")
        order.extend(k for k in keys if k not in order)
        if len(order) != len(set(order)):
            raise ValueError("Duplicate TMV IDs")
    valves = []
    mixers = []
    requests = []
    for name in order:
        block = tm.xs(name, level=1).loc[times]
        mixer = dict(
            id=name, ports=[], basis=block.temperature_basis.tolist(), mode=block["mode"].tolist()
        )
        for key, field in [
            ("target", "target_T_C"),
            ("mix", "predicted_mixed_T_C"),
            ("fraction", "hot_fraction"),
        ]:
            mixer[key] = [float(v) if pd.notna(v) else None for v in block[field]]
        for side, prefix in [("hot", "VH_"), ("cold", "VC_")]:
            key = prefix + name
            if not (block[side + "_status"].values == states.loc[times, key].values).all():
                raise ValueError(key)
            if not np.allclose(
                block[side + "_actual_m3_s"].values * 60000,
                flow.loc[times, key].values,
                rtol=1e-7,
                atol=1e-10,
            ):
                raise ValueError("Disagreement in actual flow for " + key)
            if valve_types.get(key) != "FCV":
                raise ValueError("Expected an FCV for " + key)
            sensor = upstream(key)
            mixer["ports"].append(
                dict(
                    id=key,
                    side=side,
                    pipe=sensor,
                    sample=block[side + "_inlet_T_C"].tolist(),
                    endpoint=block[side + "_endpoint_T_C"].tolist(),
                )
            )
            valves.append(key)
            requests.append((block[side + "_setting_m3_s"] * 60000).tolist())
        mixers.append(mixer)
    cvs = [l["id"] for l in model["links"] if l.get("checkValve") and l["kind"] == "pipe"]
    standalone = {name: kind for name, kind in valve_types.items() if name not in valves}
    valves.extend(standalone)
    valves.extend(cvs)
    if pumps:
        ph = read("Pump History (SI)")
    substeps = (
        read("Diagnostics (SI)").loc[times, "tmv_substeps_next_interval"].astype(int).tolist()
        if order
        else [0] * len(times)
    )
    status = {"OPEN": 1, "ACTIVE": 2, "CLOSED": 0}

    def statuses(cols):
        return [[status[v] for v in states.loc[times, k]] for k in cols]

    rows = dict(
        vState=statuses(valves),
        vFlow=flow.loc[times, valves].values.T.tolist(),
        vRequest=requests,
        pState=statuses(pumps),
    )
    for key, col, factor in [
        ("pActual", "achieved_flow_m3_s", 60000),
        ("pRequest", "requested_flow_m3_s", 60000),
        ("pDelta", "head_gain_m", 1),
        ("pReturn", "return_inlet_T_C", 1),
    ]:
        rows[key] = [(ph.xs(n, level=1).loc[times, col] * factor).tolist() for n in pumps]
    if pumps:
        channels = {"pPower": ("hydraulic_power_W", 1.0), "pEnergy": ("hydraulic_energy_J", 3600.0)}
        present = [col in ph.columns for col, _ in channels.values()]
        if any(present) and not all(present):
            raise ValueError("Incomplete pump energy records.")
        if all(present):
            for key, (col, scale) in channels.items():
                rows[key] = [(ph.xs(n, level=1).loc[times, col] / scale).tolist() for n in pumps]
    return dict(
        valveIds=valves,
        pumpIds=pumps,
        controlledCount=len(requests),
        mixers=mixers,
        parts=substeps,
        rows=rows,
        independent=standalone,
        checks=cvs,
    )


def _dashboard_surface(run, pipes):
    """Keep occupied bins only, with unrounded area-time means and durations."""
    from .indicators import ctmi, reweight_surface

    path = run / "indicators" / "surface_duration.npz"
    report = json.loads((path.parent / "indicator_summary.json").read_text())
    params = report["parameters"]
    response = params["wall_cardinal_C"]
    duration = float(report["duration_s"])
    if not report["complete"] or duration <= 0:
        raise ValueError("Incomplete run")
    metadata = dict(
        cardinal=response,
        duration=duration,
        bins=0,
        width=None,
        error=None,
        available=False,
    )
    if not path.is_file() or params.get("fixed_location_temperature") != "inner_surface":
        return metadata, b""
    reference = reweight_surface(path, lambda T: np.array([ctmi(t, response) for t in T]))
    with np.load(path, allow_pickle=False) as data:
        if float(data["duration_s"]) != duration:
            raise ValueError("Wrong surface history duration")
        indices = {n: i for i, n in enumerate(data["link_id"].tolist())}
        a = [indices[l["id"]] for l in pipes]
        sec = data["seconds"][a]
        temperature = data["mean_C"][a]
        i, j = np.nonzero(sec)
        offsets = np.r_[0, np.cumsum(np.bincount(i, minlength=len(a)))]
        body = np.r_[offsets, temperature[i, j], sec[i, j]].astype("<f8").tobytes()
        errors = [abs(reference[l["id"]] - l["values"]["wall"] * 3600) for l in pipes]
        metadata.update(
            width=1 / int(data["bins_per_C"]), error=max(errors), available=True, bins=len(i)
        )
    return metadata, body


def _dashboard_bytes(data):
    if isinstance(data, bytes):
        return data
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def heater_measurements(link_ids, boundaries):
    """Validate and order the meter locations for the flow and volume table.

    A row names one link or a list of parallel links. The INP defines
    positive flow. Never take absolute values or infer direction from a
    particular report, which might contain zero or reverse flow.
    """
    if boundaries is None:
        return {}
    if not isinstance(boundaries, dict) or not boundaries:
        raise ValueError("Supply fresh and outlet link IDs, or omit the flow table.")
    allowed = ("fresh", "bypass", "outlet", "distribution", "central_tmv_outlet",
               "circulation_return", "return_to_heaters", "return_to_tmv",
               "central_tmv_hot", "central_tmv_cold")
    unknown = [str(key) for key in boundaries if key not in allowed]
    if unknown:
        raise ValueError("Unknown measurement: " + ", ".join(unknown) +
                         ". Choose from " + ", ".join(allowed) + ".")
    missing = [key for key in ("fresh", "outlet") if key not in boundaries]
    if missing:
        raise ValueError("Missing required measurement: " + ", ".join(missing) + ".")
    available = set(link_ids)
    result = {}
    for name in allowed:
        if name not in boundaries:
            continue
        links = boundaries[name]
        if isinstance(links, str):
            links = [links]
        if not isinstance(links, (list, tuple)) or not links:
            raise ValueError(f"{name}: use a link ID or a list of parallel link IDs. "
                             "Check each INP start and end node for the intended direction.")
        if any(not isinstance(link, str) or not link.strip() for link in links):
            raise ValueError(f"{name}: each link ID must be a non-empty string.")
        if len(set(links)) != len(links):
            raise ValueError(f"{name}: include each parallel link only once.")
        for link in links:
            if link not in available:
                raise ValueError(f"{name}: unknown pipe or heater link ID {link!r}.")
        result[name] = tuple(links)

    def separate(a, b):
        if set(result.get(a, ())).intersection(result.get(b, ())):
            raise ValueError(f"Choose distinct links for {a} and {b}.")

    separate("fresh", "outlet")
    separate("fresh", "bypass")
    separate("return_to_heaters", "return_to_tmv")
    separate("bypass", "return_to_tmv")
    if "central_tmv_outlet" in result:
        hot = "central_tmv_hot" if "central_tmv_hot" in result else "outlet"
        cold = ("central_tmv_cold",) if "central_tmv_cold" in result else ("bypass", "return_to_tmv")
        separate(hot, "central_tmv_outlet")
        for row in cold:
            separate(row, hot)
            separate(row, "central_tmv_outlet")
    return result


def _heater_boundaries(model, boundaries):
    """Keep the saved dashboard row format compatible with earlier viewers."""
    lookup = {link["id"]: i for i, link in enumerate(model["links"])}
    measurements = heater_measurements(lookup, boundaries)
    return [dict(name=name, rows=[[lookup[link], 1] for link in links])
            for name, links in measurements.items()]


def _add_boundary_volumes(boundaries, flow, times, duration, totals, step=1):
    """Each signed L/min reading applies over the following reporting interval."""
    stop = len(times) - int(times[-1] == duration)
    seconds = np.minimum(step, duration - np.array(times[:stop]))
    for n, boundary in enumerate(boundaries):
        totals[n] += math.fsum(
            sign * float((flow[row, :stop] * seconds).sum(dtype=np.float64))
            for row, sign in boundary["rows"]
        ) / 60.0


def _physical_rows(wn, metadata):
    """The ordinary dashboard can use the solver's recorded physical link roles."""
    rows = []
    for name, kind in metadata["dashboard_elements"].items():
        if name not in wn.pipe_ids or kind not in ("pipe", "heater"):
            raise ValueError(f"Unexpected saved physical link {name}.")
        link = wn.get_link(name)
        rows.append(dict(ID=name, length_m=link.length, internal_diameter_m=link.diameter,
                         thermal_kind=kind, domain=metadata.get("dashboard_domains", {}).get(name)))
    return rows


def _report_maxima(pipes, stats, heat, lengths, events, times, widths):
    """Build temperature and radial maps for a run without one-second indicator maps."""
    for pipe, row in zip(pipes, stats["temp"]):
        i = int(row.argmax())
        if pipe["values"].get("temperature") is None or row[i] > pipe["values"]["temperature"]:
            pipe["values"]["temperature"] = float(row[i])
            pipe["times"]["temperature"] = times[i]

    start = int(times[0] == 0)
    gain = np.maximum(0, -heat[:, start:])
    loss = np.maximum(0, heat[:, start:])
    by_id = {p["id"]: i for i, p in enumerate(pipes)}
    for j, t in enumerate(times[start:]):
        for name, both in events.get(t, {}).items():
            gain[by_id[name], j] += both
            loss[by_id[name], j] += both
    for item, values in (("In", gain), ("Out", loss), ("Gross", gain + loss)):
        peak, total = "heatPeak" + item, "heat" + item
        rates = values / lengths / widths[start:]
        for pipe, row in zip(pipes, rates):
            v, stamp = pipe["values"], pipe["times"]
            j = int(row.argmax())
            if row[j] > v.get(peak, -1):
                v[peak] = float(row[j])
                stamp[peak] = times[j + start] if row[j] > 0 else None
            valid = np.flatnonzero(row)
            if len(valid):
                stamp[total] = times[start + int(valid[-1])]
            else:
                stamp.setdefault(total, None)



def _dashboard_block(reader, model, times, metadata, upstream, valve_types, events, carry, ranges):
    """Read each table once within this window. Keep only prefix sums between windows."""
    cache = {}

    def read(table, group="results"):
        if table not in cache:
            cache[table] = reader.read(table, group)
        return cache[table]

    outlets = metadata["fixture_ids"]
    links = [link["id"] for link in model["links"]]
    pipes = [link for link in model["links"] if link["kind"] == "pipe"]
    names = [pipe["id"] for pipe in pipes]
    heaters = [link["id"] for link in model["links"] if link["kind"] == "heater"]
    tables = {
        "temp": ("Link Temperature (C)", links),
        "flow": ("Link Flow (L_min)", links),
        "velocity": ("Link Velocity (m_s)", links),
        "rj": ("Radial Heat Transferred (J)", names),
        "net": ("Net Heat Change in Pipes (J)", names),
        "heater": ("Heater Heat Added (J)", heaters),
        "nt": ("Node Temperature (C)", outlets),
        "demand": ("Node Demand (L_min)", outlets),
        "pressure": ("Node Pressure (m)", outlets),
        "head": ("Node Head (m)", outlets),
    }
    from .results import WALL_TABLES
    histories = metadata.get("_wall_history", [])
    for key in histories:
        tables[key] = WALL_TABLES[key], names
    status_ids = (
        list(valve_types)
        + [p["id"] for p in model["pumps"]]
        + [p["id"] for p in pipes if p.get("checkValve")]
    )
    if status_ids:
        cache["Link Status"] = reader.read("Link Status", columns=status_ids)
    devices = _device_reports(read, model, times, upstream, valve_types)
    coords = {name: i for i, name in enumerate(links)}
    pipe_rows = [coords[name] for name in names]
    columns = {}
    descriptors = {}
    for key, (table, fields) in tables.items():
        node = key in ("nt", "pressure", "demand", "head")
        count = len(outlets) if node else len(links)
        out = np.full((count, len(times)), np.nan, dtype="<f8")
        low = high = 0.0
        if fields:
            frame = read(table, "heat" if key in ("rj", "net", "heater") else "results")
            if not np.array_equal(frame.index, times) or not set(fields) <= set(frame.columns):
                raise ValueError(f"Unexpected reports or IDs in {table}")
            values = frame[fields]
            v = values.values.T.astype("<f8")
            if not np.isfinite(v).all():
                raise ValueError(f"Missing or nonfinite values in {table}")
            if key == "pressure":
                v *= metadata["pressure_reporting_kPa_per_m"]
            out[list(range(count)) if node else [coords[name] for name in fields]] = v
            low, high = float(v.min()), float(v.max())
        columns[key] = out
        descriptors[key] = [count, low, high]
        cache.pop(table, None)

    # The map uses a single colour scale for the entire time domain. Retain
    # the earliest time of tied peaks, including peaks beyond the opening block.
    flow = np.abs(columns["flow"][pipe_rows])
    moving = flow > 2e-8 * 60000
    lengths = np.array([p["length_m"] for p in pipes])[:, None]
    step = metadata.get("time_step_s", 1)
    before = np.asarray(times)
    first = metadata.get("_first", times[0] // step)
    widths = np.maximum(1, np.diff(before, prepend=max(0, (first - 1) * step)))
    stats = {
        "temp": columns["temp"][pipe_rows],
        "flow": np.where(moving, flow, 0.0),
        "velocity": np.where(moving, np.abs(columns["velocity"][pipe_rows]), 0.0),
        "rw": -columns["rj"][pipe_rows] / lengths / widths,
    }
    for key in histories:
        values = stats[key] = columns[key][pipe_rows]
        if key == "inner":
            for pipe, line, j in zip(pipes, values, values.argmax(axis=1)):
                if line[j] > pipe["values"].get("peakInner", -float("inf")):
                    pipe["values"]["peakInner"] = float(line[j])
                    pipe["times"]["peakInner"] = times[j]
        else:
            field = "wall" if key == "nowTWPE" else "fixedTreatment"
            previous = metadata.setdefault("_last_" + key, np.zeros(len(pipes)))
            if ((not times[0] and np.any(values[:, 0] != 0))
                    or np.any(values[:, 0] < previous)
                    or np.any(np.diff(values, axis=1) < 0)):
                raise ValueError(f"Invalid cumulative history in {key}")
            # One global maximum is enough to keep the daily colour scale
            # stable during playback. Use actual elapsed seconds, including
            # the last interval when it is shorter than a full time step.
            if key == "nowLR" and values.size and times[-1] > 0:
                begin = 1 if times[0] == 0 else 0
                daily_peak = float(np.max(
                    values[:, begin:].max(axis=0) * 86400.0 / before[begin:]
                ))
                ranges["dailyTLRP"] = [0.0, max(ranges.get("dailyTLRP", (0, 0))[1], daily_peak)]
            metadata["_last_" + key] = values[:, -1].copy()
            if times[-1] == metadata["duration_s"]:
                totals = [pipe["values"][field] for pipe in pipes]
                if not np.allclose(totals, values[:, -1], rtol=1e-10, atol=1e-12):
                    raise ValueError(f"{key} history disagrees with saved pipe totals.")
    if metadata.get("_derive_maps"):
        _report_maxima(pipes, stats, columns["rj"][pipe_rows], lengths, events, times, widths)
    for key, values in stats.items():
        if key == "rw" and times[0] == 0:
            values = values[:, 1:]
        low, high = ranges.get(key, (float("inf"), -float("inf")))
        ranges[key] = [min(low, float(values.min())), max(high, float(values.max()))]
        if key in ("flow", "velocity"):
            layer = "maxFlow" if key == "flow" else "maxV"
            for pipe, line, j in zip(pipes, values, values.argmax(axis=1)):
                if line[j] > pipe["values"].get(layer, -1.0):
                    pipe["values"][layer] = float(line[j])
                    pipe["times"][layer] = times[j] if line[j] > 0 else None

    # Prefixes exclude this block. A first-row interval at t > 0 belongs
    # to this block, even when its start is the previous block's last report.
    details = {key: values.tolist() for key, values in carry.items()}
    if step != 1:
        details["intervals"] = widths.tolist()
        details["following"] = np.minimum(step, metadata["duration_s"] - before).tolist()
    # Heat reports index the preceding interval. Flow reports index the following one.
    if model.get("heaterBoundaries"):
        _add_boundary_volumes(
            model["heaterBoundaries"], columns["flow"], times, metadata["duration_s"], carry["volumeL"], step
        )
    pipe_index = {name: i for i, name in enumerate(names)}
    corrections = []
    for j, t in enumerate(times):
        if not t:
            continue
        heat = columns["rj"][pipe_rows, j]
        carry["gainJ"] += np.maximum(-heat, 0)
        carry["lossJ"] += np.maximum(heat, 0)
        for name, joules in events.get(t, {}).items():
            i = pipe_index[name]
            corrections.append([i * len(times) + j, joules])
            carry["gainJ"][i] += joules
            carry["lossJ"][i] += joules
        for name in heaters:
            i = coords[name]
            carry["heaterJ"][i] += columns["heater"][i, j]
    details["cancelJ"] = corrections
    return descriptors, devices, details, np.concatenate(list(columns.values()), axis=0)


def _dashboard_clock_start(metadata, inp):
    """Prefer the run clock. Otherwise use an explicit clock in the input file.

    Return seconds after midnight if an INP time is recognised. When no reliable
    start is present the viewer labels the time as relative to the start.
    """
    import re

    supplied = metadata.get("clock_start")
    if supplied is not None and str(supplied).strip():
        return supplied
    in_times = False
    for raw in Path(inp).read_text(encoding="utf-8-sig").splitlines():
        line = raw.partition(";")[0].strip().upper()
        if line.startswith("["):
            in_times = line == "[TIMES]"
            continue
        if not in_times:
            continue
        match = re.fullmatch(
            r"START\s+CLOCKTIME\s+(\d{1,2})(?::([0-5]\d)(?::([0-5]\d))?)?\s*(AM|PM)?",
            line,
        )
        if match is None:
            continue
        hour, minute, second, suffix = match.groups()
        hour = int(hour)
        if suffix:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if suffix == "PM" else 0)
        if hour > 23:
            return None
        return hour * 3600 + int(minute or 0) * 60 + int(second or 0)
    return None


def _attach_pipe_properties(pipes, metadata, workbook=None):
    """Attach one validated record to each ordinary pipe, preserving the report order."""
    properties = metadata.get("dashboard_pipe_properties")
    if workbook is not None:
        from .inputs import load_network_properties
        from .results import _dashboard_pipe_properties

        expected = metadata.get("input_files", {}).get("network_properties", {}).get("sha256")
        path = Path(workbook)
        if not expected or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("The network properties workbook does not match the saved run.")
        supplied = _dashboard_pipe_properties(load_network_properties(path))
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("The network properties workbook changed while reading.")
        if properties is not None:
            # A matching workbook may supply the coefficient omitted from older runs.
            if not isinstance(properties, dict) or set(properties) != set(supplied):
                raise ValueError("The saved pipe IDs differ from this workbook.")
            for link_id, item in properties.items():
                record = supplied[link_id].copy()
                if isinstance(item, dict) and "k_insulator_W_mK" not in item:
                    record.pop("k_insulator_W_mK", None)
                if record != item:
                    raise ValueError("The saved pipe properties differ from this workbook.")
        properties = supplied
    if properties is None:
        return  # An older run can still display the INP diameters.
    if not isinstance(properties, dict) or set(properties) != {p["id"] for p in pipes}:
        raise ValueError("Pipe property IDs must match all ordinary pipes in the dashboard.")
    for pipe in pipes:
        item = properties[pipe["id"]]
        if not isinstance(item, dict):
            raise ValueError("Invalid construction record for " + pipe["id"])
        material, product = item.get("pipe_material"), item.get("insulation_product", "")
        thickness = item.get("insulation_mm")
        if (not isinstance(material, str) or not material.strip() or not isinstance(product, str)
                or type(thickness) not in (float, int) or not math.isfinite(thickness)
                or thickness < 0):
            raise ValueError("Invalid construction record for " + pipe["id"])
        if thickness and "k_insulator_W_mK" in item:
            k = item["k_insulator_W_mK"]
            if type(k) not in (float, int) or not math.isfinite(k) or k <= 0:
                raise ValueError("Invalid insulation conductivity for " + pipe["id"])
            pipe["k_insulator_W_mK"] = k
        pipe.update(pipe_material=material.strip(), insulation_mm=thickness,
                    insulation_product=product.strip() if thickness else "")


def export_dashboard(
    spec, output, *, block_reports=360, note=print, heater_boundaries=None,
    network_properties=None, _radial_rows=None,
):
    """Export a generic single-case HTML and, for long runs, a seekable history.

    The exporter caches the first block. External histories are matched before
    displaying any results. Self-contained simulations open immediately.
    Use the physical report grid of this run, including a shorter last interval.
    For long runs, .thplots indexes exact series, two levels of extrema and
    pages by map layer. Short runs stay self-contained. The exporter reads
    the saved reports once and never writes an intermediate history.
    For the flow table, pass heater_boundaries with fresh and outlet
    plus any relevant measurements. Use a link ID or list of parallel
    IDs per row. The INP start-to-end direction must match each row.
    For older runs, network_properties can provide the recorded workbook.
    Its SHA-256 must match the run metadata before any data are attached.
    """
    from contextlib import nullcontext
    from dataclasses import replace
    from .results import PlotWriter, _ResultReader, _radial_reversals, row_layout

    if type(block_reports) is not int or not 2 <= block_reports <= 3600:
        raise ValueError("Select between 2 and 3600 reports per block.")
    run = data_directory(spec.run)
    record = json.loads((run / "run_summary.json").read_text(encoding="utf-8-sig"))
    md = dict(record["metadata"])
    histories = md["_wall_history"] = record.get("coupled", {}).get("wall_history", [])
    if histories not in ([], ["inner"], ["inner", "nowTWPE", "nowLR"]):
        raise ValueError("Unrecognised wall history.")
    md.setdefault("fixture_ids", record.get("coupled", {}).get("fixture_ids", []))
    md.setdefault("pressure_reporting_kPa_per_m", KPA_PER_METRE)
    duration = md["duration_s"]
    step = md["time_step_s"]
    if (not 1 <= step == int(step) or not 1 <= duration == int(duration)
            or not (run / "chunks.jsonl").is_file()):
        raise ValueError("Choose a completed streamed result with whole-second report times.")
    step, duration = int(step), int(duration)
    total = math.ceil(duration / step) + 1
    if record.get("coupled", {}).get("report_frames", total) != total:
        raise ValueError("Unexpected number of saved reports.")
    output = Path(output)
    if output.suffix.lower() != ".html":
        raise ValueError("Use an HTML output file.")
    plots = output.with_suffix(".thplots")
    if any(os.path.lexists(target) for target in (output, plots)):
        raise FileExistsError(f"Choose a fresh dashboard name for {output.name}.")
    basic = not (run / "indicators/indicator_summary.json").is_file()
    if basic and not md.get("dashboard_elements"):
        raise ValueError("Missing both the indicator summary and the saved link roles.")
    if basic and (run / "indicators/indicator_pipe_map.csv").is_file():
        raise ValueError("Incomplete indicator directory.")
    derive_maps = basic or step != 1
    model, summary, _ = load_case(
        replace(spec, radial=not derive_maps and _radial_rows is None),
        reports_only=basic, allow_schematic=True,
    )
    pipes = [link for link in model["links"] if link["kind"] == "pipe"]
    if _radial_rows is not None:
        _add_radial_layers(run, spec.label, model["links"], duration, reduced=_radial_rows)
    _attach_pipe_properties(pipes, md, network_properties)
    model["heaterBoundaries"] = _heater_boundaries(model, heater_boundaries)
    if not pipes:
        raise ValueError("A network map needs at least one ordinary pipe.")
    if basic:
        surface, buffer = dict(duration=duration, available=False, bins=0), b""
    else:
        surface, buffer = _dashboard_surface(run, pipes)
    if surface["duration"] != duration:
        raise ValueError("Inconsistent report duration.")
    pipe_ids = {p["id"] for p in pipes}
    events = _radial_reversals(run, pipe_ids, summary)
    ages = [None] * len(pipes)
    if not basic:
        with (run / "indicators/indicator_pipe_map.csv").open(encoding="utf-8-sig") as f:
            index = {row["ID"]: row for row in csv.DictReader(f)}
        ages = [number(index[p["id"]].get("water_age_mean_final_s")) for p in pipes]
    upstream, valve_types = _device_connections(Path(spec.inp), model)
    metrics = {k: dict(v) for k, v in METRICS.items() if not k.startswith("lr")}
    if basic:
        metrics = {"temperature": metrics["temperature"]}
        if any(p.get("domain") is not None for p in pipes):
            metrics["domain"] = dict(METRICS["domain"])
    elif all("fixedTreatment" in p["values"] for p in pipes):
        metrics["fixedTreatment"] = dict(label="Fixed-location TLRP", unit="log₁₀")
    for key, (label, field, _) in RADIAL_LAYERS.items():
        metrics[key] = dict(label=label, unit="W/m" if field.endswith("_W_per_m") else "kWh/m")
    # Limit the uncompressed numeric payload independently of the plot guard.
    if "inner" in histories:
        metrics["peakInner"] = dict(label="Maximum inner wall temperature", unit="°C")
    width = 8 * ((6 + len(histories)) * len(model["links"]) + 4 * len(md["fixture_ids"]))
    block = min(block_reports, (24 * 1024**2) // max(1, width))
    if block < 2:
        raise ValueError("A single block would exceed the viewer memory budget.")
    ranges = {}
    carry = dict(
        gainJ=np.zeros(len(pipes)),
        lossJ=np.zeros(len(pipes)),
        heaterJ=np.zeros(len(model["links"])),
        volumeL=np.zeros(len(model["heaterBoundaries"])),
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as staging:
        stage = Path(staging)
        write_plots = total > block
        writer = None
        if write_plots and any(os.path.lexists(p) for p in opener_paths(output)):
            raise FileExistsError("Keep all the files of the previous dashboard together.")
        # Tie the viewer to the network, report order and device records
        # without building a second multi-gigabyte file.
        identity = hashlib.sha256()
        if write_plots:
            identity.update(_dashboard_bytes(dict(network=model, outlets=md["fixture_ids"])))
            # Include the specific run record, clock and INP even if two cases
            # use the same network and produce identical values in every row.
            identity.update((run / "run_summary.json").read_bytes())
            identity.update(Path(spec.inp).read_bytes())
            if note:
                note(f"{spec.label} · building indexed maps and plots in {plots.name}")
        with ((stage / plots.name).open("x+b") if write_plots else nullcontext()) as traces:
            # Reuse the checked chunk directory. Only cache decoded tables from one block.
            index_reader = _ResultReader(run, record, None, None)
            parts = index_reader._parts("chunks.jsonl")
            from time import monotonic
            began = last_progress = monotonic()
            for start in range(0, total, block):
                md["_first"] = start
                md["_derive_maps"] = derive_maps
                times = [min(i * step, duration) for i in range(start, min(total, start + block))]
                reader = _ResultReader(run, record, times[0], times[-1])
                reader.ranges["chunks.jsonl"] = [
                    (offset, part)
                    for offset, part in parts
                    if part["end_time_s"] >= times[0] and min(offset * step, duration) <= times[-1]
                ]
                descriptors, devices, details, values = _dashboard_block(
                    reader, model, times, md, upstream, valve_types, events, carry, ranges
                )
                if start == 0:
                    first = dict(
                        times=times,
                        descriptors=descriptors,
                        savedDetails=dict(endAgeS=ages, **details),
                    )
                    payload = dict(
                        series=values.tobytes(), devices=devices, surface=buffer, profiles=b""
                    )
                if traces is not None:
                    if writer is None:
                        layout = row_layout(
                            dict(network=model, descriptors=descriptors, outlets=md["fixture_ids"]),
                            devices,
                        )
                        writer = PlotWriter(traces, layout, total, block,
                                            boundaries=model.get("heaterBoundaries", ()))
                    identity.update(memoryview(np.ascontiguousarray(values)).cast("B"))
                    identity.update(_dashboard_bytes(dict(devices=devices, details=details)))
                    writer.add(start, values, devices, details)
                if note and (start == 0 or times[-1] == duration or monotonic() - last_progress > 20):
                    size = f" · indexed {traces.tell() / 1024**2:,.1f} MiB" if traces is not None else ""
                    last_progress = monotonic()
                    done = start + len(times)
                    eta = (last_progress - began) * (total-done) / done / 60
                    note(f"{spec.label} · {done:,}/{total:,} reports ({done / total:.2%}){size} · ETA {eta:.1f} min")
            if writer is not None:
                plot_bytes = writer.finish(source=identity.hexdigest())
                if note:
                    note(f"{plots.name} · {writer.num:,} series · {plot_bytes / 1024**2:,.1f} MiB")
                    note(" · ".join(f"{k} {v / 1024**2:,.1f} MiB" for k, v in writer.cost.items()))
        if derive_maps:
            for i, pipe in enumerate(pipes):
                per_kwh = pipe["length_m"] * 3600000
                gain, loss = float(carry["gainJ"][i]), float(carry["lossJ"][i])
                pipe["values"].update(heatIn=gain/per_kwh, heatOut=loss/per_kwh,
                                      heatGross=(gain+loss)/per_kwh)
        for key, layer in [("gainJ", "heatIn"), ("lossJ", "heatOut")]:
            expected = [p["values"][layer] * 3600000 * p["length_m"] for p in pipes]
            if not np.allclose(expected, carry[key], rtol=1e-9, atol=1e-6):
                raise ValueError("Radial prefix sums disagree with the whole-run map.")
        descriptor = None
        if writer is not None:
            descriptor = dict(block=block, source=identity.hexdigest(), indexDigest=writer.directory_digest,
                              plots=dict(file=plots.name, bytes=plot_bytes))
        model["finalVolumesL"] = carry["volumeL"].tolist()
        payload["model"] = dict(
            **first,
            reportStepS=step,
            network=model,
            metrics=metrics,
            outlets=md["fixture_ids"],
            surface=surface,
            kPaPerMetre=md["pressure_reporting_kPa_per_m"],
            clockStart=_dashboard_clock_start(md, spec.inp),
            history=descriptor,
            scales=ranges,
        )
        template = Path(__file__).with_name("assets") / "network_dashboard.html"
        text = template.read_text(encoding="utf-8").replace(
            "__MAP_COLOURS__", template.with_name("map_colours.js").read_text(encoding="utf-8")
        )
        for key, data in payload.items():
            placeholder = "{{" + key + ".b64}}"
            if text.count(placeholder) != 1:
                raise ValueError(f"Missing dashboard field {key}")
            blob = gzip.compress(_dashboard_bytes(data), compresslevel=4, mtime=0)
            text = text.replace(placeholder, base64.b64encode(blob).decode("ascii"))
        page = text.encode("utf-8")
        (stage / output.name).write_bytes(page)
        targets = [output]
        if writer:
            cmd, app = write_openers(stage / output.name, page, plot_bytes, writer.directory_digest)
            targets = [plots, output, output.parent / app.name, output.parent / cmd.name]
        place_new(stage, targets)
    return output

# ==========================================================================
# Command line
# ==========================================================================


def _open_cli(argv):
    parser = argparse.ArgumentParser(
        prog="python -m thapps.dashboard open",
        description="Open one saved dashboard with its matching local results.",
    )
    parser.add_argument("html", type=Path)
    args = parser.parse_args(argv)
    try:
        open_dashboard(args.html)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


def _share_cli(argv):
    parser = argparse.ArgumentParser(
        prog="python -m thapps.dashboard share",
        description="Check a pair, prepare download parts or configure a hosted dashboard.",
    )
    parser.add_argument("html", type=Path)
    parser.add_argument("results", type=Path)
    parser.add_argument("--parts", type=Path)
    parser.add_argument("--web-url")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        share_dashboard(args.html.read_bytes(), args.results, parts=args.parts,
                        web_url=args.web_url, output=args.output)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(1, f"Unable to prepare dashboard. {exc}\n")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["open"]:
        return _open_cli(argv[1:])
    if argv[:1] == ["share"]:
        return _share_cli(argv[1:])
    p = argparse.ArgumentParser(
        description="Export the network dashboard from saved THAPPS results.",
        epilog="For an existing dashboard use python -m thapps.dashboard open --help "
               "or python -m thapps.dashboard share --help.",
    )
    p.add_argument("--case", nargs=3, metavar=("LABEL", "RUN", "INP"), required=True)
    p.add_argument("--geometry", type=Path)
    p.add_argument("--equipment", type=Path)
    p.add_argument("--map-units-per-metre", type=float)
    p.add_argument("--output", type=Path, required=True)
    # Older full-dashboard commands explicitly selected the only remaining format.
    p.add_argument("--dashboard", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--block-reports", type=int, help="Maximum reports in a history block")
    p.add_argument("--open", action="store_true", help="Open this dashboard locally with its results")
    p.add_argument("--network-properties", type=Path,
                   help="Original network workbook for material and insulation layers for saved runs")
    p.add_argument("--heater-boundaries", type=Path, help="JSON mapping fresh, outlet and optional rows to link IDs or lists of parallel IDs")
    args = p.parse_args(argv)
    label, run, inp = args.case
    spec = Case(label, Path(run), Path(inp), args.geometry, args.equipment, args.map_units_per_metre)
    block = args.block_reports if args.block_reports is not None else 360
    boundaries = (
        json.loads(args.heater_boundaries.read_text(encoding="utf-8-sig"))
        if args.heater_boundaries else None
    )
    exported = export_dashboard(
        spec, args.output, block_reports=block, heater_boundaries=boundaries,
        network_properties=args.network_properties,
    )
    print(exported)
    if args.open:
        open_dashboard(exported)


if __name__ == "__main__":
    main()
