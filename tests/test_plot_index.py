"""Build a trace file from the exporter and read a small subset in the chart worker."""

import base64
import gzip
import hashlib
import json
from pathlib import Path
import struct
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

import numpy as np

from thapps.results import MAGIC, PlotWriter, read_plot_series, row_layout


class PlotIndexTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.html = root / "run.html"
        self.output = root / "run.thplots"
        keys = ("temp", "flow", "velocity", "rj", "net", "heater", "nt", "demand", "pressure", "head")
        devices = {"rows": {k: [] for k in (
            "pActual", "pRequest", "pState", "pReturn", "pDelta", "vFlow", "vRequest", "vState"
        )}}
        self.index = {"source": hashlib.sha256(b"fixture").hexdigest(), "block": 3600}
        data = {
            "surface": {"duration": 7200.0},
            "network": {"links": [{"kind": "pipe", "id": "P", "length_m": 2}]},
            "outlets": ["B"],
            "descriptors": {key: [1] for key in keys},
            "history": self.index,
        }

        self.layout = row_layout(data, devices)
        with self.output.open("w+b") as stream:
            writer = PlotWriter(stream, self.layout, 7201, 3600)
            for base, count in ((0, 3600), (3600, 3600), (7200, 1)):
                values = np.zeros((len(keys), count), dtype="<f8")
                values[0] = np.arange(count) + base
                values[1] = -0.001
                values[3] = 16
                values[7] = np.arange(count) + base == 7199
                writer.add(base, values, devices, {})
            size = writer.finish(source=self.index["source"])
            self.index.update(indexDigest=writer.directory_digest, plots={"file": self.output.name, "bytes": size})

        def element(key, value):
            text = base64.b64encode(gzip.compress(json.dumps(value).encode())).decode()
            return f'<script id="{key}" type="application/octet-stream">{text}</script>'

        self.html.write_text(element("model", data) + element("devices", devices), encoding="utf-8")

    def test_reject_reordered_or_incomplete_input(self):
        with (self.output.parent / "trial").open("w+b") as stream:
            writer = PlotWriter(stream, self.layout, 7201, 3600)
            with self.assertRaisesRegex(ValueError, "out of sequence"):
                writer.add(3600, np.zeros((len(self.layout[1]), 3600)), {}, {})
            with self.assertRaisesRegex(ValueError, "Incomplete plot index"):
                writer.finish(source=self.index["source"])

    def test_corruption_of_the_directory_fails_before_reading_a_trace(self):
        with self.output.open("r+b") as stream:
            stream.seek(-45, 2)
            stream.write(b"!")
        with self.assertRaisesRegex(ValueError, "Damaged plot directory"):
            read_plot_series(self.html, self.output, [("temp", "P")])

    def test_export_identity_is_required(self):
        script = self.html.read_text(encoding="utf-8")
        text = script.split(">", 1)[1].split("<", 1)[0]
        model = json.loads(gzip.decompress(base64.b64decode(text)))
        model["history"]["indexDigest"] = "0" * 64
        other = base64.b64encode(gzip.compress(json.dumps(model).encode())).decode()
        self.html.write_text(script.replace(text, other), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "another history"):
            read_plot_series(self.html, self.output, [("temp", "P")])

    def test_selective_query_and_corruption_outside_selection(self):
        keys = [("temp", "P"), ("demand", "B")]
        data = read_plot_series(self.html, self.output, keys, start_s=7198, end_s=7200)
        self.assertEqual(data[keys[0]].tolist(), [7198, 7199, 7200])
        self.assertEqual(data[keys[1]].tolist(), [0, 1, 0])
        with self.assertRaises(KeyError):
            read_plot_series(self.html, self.output, [("temp", "other")])
        with self.assertRaisesRegex(ValueError, "inclusive"):
            read_plot_series(self.html, self.output, keys, end_s=7201)
        with self.output.open("r+b") as stream:
            stream.seek(-12, 2)
            length = struct.unpack("<I", stream.read(4))[0]
            stream.seek(-44-length, 2)
            index = json.loads(stream.read(length))
            stream.seek(8 + sum(index["sizes"][:index["raw"][0]]) + 32)
            stream.write(b"BAD")
        # The second tile and the other series remain independently readable.
        last = read_plot_series(self.html, self.output, keys, start_s=7200)
        self.assertEqual(last[keys[0]][0], 7200)
        demand = read_plot_series(self.html, self.output, [keys[1]])
        self.assertEqual(demand[keys[1]].sum(), 1)
        with self.assertRaisesRegex(ValueError, "Damaged plot tile"):
            read_plot_series(self.html, self.output, keys)

    @skipUnless(shutil.which("node"), "JavaScript integration needs Node.js 20 or newer")
    def test_worker_reads_only_chosen_rows_across_tiles(self):
        if int(subprocess.check_output(["node", "-p", "process.versions.node.split('.')[0]"])) < 20:
            self.skipTest("JavaScript integration needs Node.js 20 or newer")
        template = Path(__file__).parents[1] / "thapps" / "assets" / "network_dashboard.html"
        code = template.read_text(encoding="utf-8")

        def between(start, end):
            i = code.index(start)
            return code[i:code.index(end, i + 1)]

        setup = (
            'import assert from "node:assert/strict";\n'
            f'const file=new Blob([Buffer.from("{base64.b64encode(self.output.read_bytes()).decode()}","base64")]);\n'
            f"const historyIndex={json.dumps(self.index)},lastReport=7200,N=7201,intervalAfter=()=>1;\n"
            + between("function emptyTrace(", "const laneName=")
            + between("const laneName=", "const viewState=")
            + between("const hashHex=", "function blockPlan(")
            + between("function startPlotWorker(", "function showPlotCost(")
            + between("let fastMap=", "function boundaryPoint(")
        )
        checks = """
        const groups={link:{temp:1,flow:1,velocity:1,rw:1,net:1},node:{nt:1,demand:1,pressure:1,head:1},
          heater:{hWater:1,hPower:1,hInlet:1,hEnergy:1},valve:{vFlow:1,vRequest:1,vState:1},
          pump:{pActual:1,pRequest:1,pState:1,pDelta:1,pReturn:1}};
        const ids={link:[1],node:[1],heater:[],valve:[],pump:[]},fcvCount=0;
        const plotIndex=await openPlotIndex(file);
        const missing=['temp','demand'].map(k=>({k,i:0,id:laneName(k,0),step:1}));
        const plan={a:7198,b:7200,missing};
        assert.equal(fastPlan(plan).count,4);
        const calls=[];
        const original=file.slice.bind(file);
        file.slice=(start,end)=>{calls.push([start,end]);return original(start,end)};
        const self={};
        plotReader();
        let result;
        self.postMessage=msg=>{if(msg.error)throw Error(msg.error);if(msg.results)result=msg.results};
        let task;
        startPlotWorker({postMessage:data=>{task=self.onmessage({data})}},plan);
        await task;
        assert.equal(calls.length,4);
        assert.equal(calls.reduce((n,[a,b])=>n+b-a,0),plan.io.bytes);
        assert.deepEqual([...result[0].lo],[7198,7199,7200]);
        assert.deepEqual([...result[1].lo],[0,1,0]);
        for(const step of [60,360,720]){
          const selection={a:1,b:7200,step,missing:missing.map(t=>({...t,step}))};
          calls.length=0;
          startPlotWorker({postMessage:data=>{task=self.onmessage({data})}},selection);
          await task;
          assert.equal(calls.length,4); // one raw edge + one summary for each
          assert.equal(result[0].lo[0],1);
          assert.equal(result[0].hi[0],step-1);
          assert.equal(result[1].hi.at(-2),1);
          assert.equal(result[1].maxAt.at(-2),7199);
          assert.equal(result[0].minAt.at(-1),7200);
          assert.equal(result[1].hi.at(-1),0);
        }
        // Exercise an elapsed-time curve in the same request as an ordinary
        // precomputed band. The single nonzero sample is just before a tile edge.
        const mix={a:0,b:7200,step:60,missing:[
          {k:'demand',i:0,id:'demand:0|average',step:60,factor:86400,dt:150,duration:1079995},
          {k:'temp',i:0,id:'temp:0',step:60}
        ]};
        calls.length=0;
        startPlotWorker({postMessage:data=>{task=self.onmessage({data})}},mix);
        await task;
        assert.equal(result[0].maxAt[119],7199);
        assert.equal(result[0].hi[119],86400/(7199*150));
        assert.equal(result[0].minAt[0],1);
        assert.equal(result[1].hi[0],59);
        assert.deepEqual([...new Set(mix.io.groups.map(g=>g.unit))].sort((a,b)=>a-b),[1,60]);
        assert.equal(calls.reduce((n,[a,b])=>n+b-a,0),mix.io.bytes);
        // Select adjacent rows in reverse order and one separated row.
        // Two tiles need six local slices but just four HTTP requests.
        const multi={a:7198,b:7200,missing:['flow','temp','demand'].map(k=>({k,i:0,id:laneName(k,0),step:1}))};
        const runMulti=()=>{startPlotWorker({postMessage:data=>{task=self.onmessage({data})}},multi);return task};
        calls.length=0;
        await runMulti();
        assert.equal(calls.length,6);
        const expected=result,savedFetch=globalThis.fetch;
        let damage=false;
        globalThis.fetch=async(url,opt)=>{
          const [a,b]=opt.headers.Range.slice(6).split('-').map(Number);
          const bytes=new Uint8Array(await file.slice(a,b+1).arrayBuffer());
          if(damage)bytes[bytes.length-1]^=1;
          return new Response(bytes,{status:206,headers:{
            'Content-Range':'bytes '+a+'-'+b+'/'+file.size,'Content-Length':String(bytes.length)
          }});
        };
        plotIndex.file={webURL:'https://data.example.org/file',size:file.size};
        calls.length=0;
        await runMulti();
        assert.equal(calls.length,4);
        assert.equal(calls.reduce((n,[a,b])=>n+b-a,0),multi.io.bytes);
        assert.deepEqual(result,expected);
        damage=true;
        await assert.rejects(runMulti(),/failed verification/);
        plotIndex.file=file;
        globalThis.fetch=savedFetch;
        // Move by one second within a page, then switch layer at the same time.
        const L=[{length_m:2}],fileStats={mapBlocks:0,mapBytes:0},accumulated={};
        const mapHint=()=>{},shortName=x=>x,fmtBytes=x=>String(x);
        calls.length=0;
        for(const t of [460,461,479]){
          const frame=await readMapFrame(plotIndex,t,'temp');
          assert.equal(frame.values[0],t)
        }
        assert.equal(calls.length,1);
        const rate=await readMapFrame(plotIndex,479,'rw');
        assert.equal(rate.values[0],-8);
        assert.equal(calls.length,2);
        const next=await readMapFrame(plotIndex,480,'temp');
        assert.equal(next.values[0],480);
        assert.equal(calls.length,3);
        assert.equal((await readMapFrame(plotIndex,7200,'temp')).values[0],7200);
        assert.equal(fileStats.mapBlocks,4);
        """
        test = subprocess.run(["node", "--input-type=module", "-"], input=setup+checks,
                              capture_output=True, text=True, timeout=20)
        self.assertEqual(test.returncode, 0, test.stderr)

    def test_non_aligned_tiles_and_state_masks(self):
        """A minute straddles two source tiles. Retain ties, state 1 and the tail."""
        from thapps.results import BAND, Envelopes
        from types import SimpleNamespace

        pieces = []
        writer = SimpleNamespace(num=2, n=739, layout=[{"temp": 1, "vState": 1}],
                                 sizes=pieces, put=pieces.append, check_space=lambda n: None)
        output = Envelopes(writer)
        samples = np.zeros((2, writer.n))
        samples[0, 0] = np.nan
        samples[0, [59, 60, 127, 357, 719, 738]] = [13, 13, -3, -3, 21, 17]
        samples[1, [20, 59, 60, 719, 738]] = [1, 2, 2, 1, 1]
        for i in range(0, writer.n, 37):
            output.add(samples[:, i:i+37], i + 37 >= writer.n)
        for level, width in enumerate((60, 360)):
            for row in range(2):
                data = np.frombuffer(pieces[level*2+row], dtype=BAND)
                self.assertEqual(len(data), (writer.n+width-1)//width)
                for j, band in enumerate(data):
                    raw = samples[row, j*width:(j+1)*width]
                    self.assertEqual(band["low"], np.nanmin(raw))
                    self.assertEqual(band["high"], np.nanmax(raw))
                    self.assertEqual(band["min_at"], np.nanargmin(raw))
                    self.assertEqual(band["max_at"], np.nanargmax(raw))
                    if row:
                        self.assertEqual(band["flags"], np.bitwise_or.reduce(1 << raw.astype("u1")))

    def test_map_pages_and_reversal_ledger(self):
        """A reversed pipe keeps its direction and its gross gain and loss."""
        from thapps.results import write_maps
        from types import SimpleNamespace

        values = np.array([[-2]*61, [3]*61], dtype="<f8")
        layout = (2, {"flow": slice(0, 1), "rj": slice(1, 2)}, np.array([0]), None, [],
                  {"vRequest": 0})
        raw = np.array([[26]*61, [2]*61, [.6]*61], dtype="<f8")
        pieces = []
        writer = SimpleNamespace(map_at=[], sizes=pieces, put=pieces.append,
                                 boundaries=[dict(rows=[[0, -1]])], layout=layout)
        details = dict(gainJ=[10], lossJ=[20], volumeL=[5], cancelJ=[(1, .5), (31, 1.25)])
        write_maps(writer, values, raw, {}, details, 10)
        self.assertEqual(len(pieces), 13)

        def read(i, rows, width):
            src = np.frombuffer(pieces[i], dtype="u1", count=rows*width*8)
            words = src.reshape(8, -1).T.copy().view("<u8").reshape(rows, width)
            return np.bitwise_xor.accumulate(words, axis=1).view("<f8")

        np.testing.assert_equal(read(0, 1, 30), 26)
        np.testing.assert_equal(read(1, 1, 30), -2)
        np.testing.assert_equal(read(2, 1, 30), -.6)
        np.testing.assert_equal(read(7, 1, 32)[0, :2], [10.5, 110.5])
        self.assertEqual(struct.unpack("<IId", pieces[7][-16:]), (0, 1, 1.25))
        np.testing.assert_equal(read(11, 1, 3)[0], [11.75, 201.75, 3])
        np.testing.assert_allclose(read(12, 2, 61)[1], 5 + np.arange(61)*2/60)
