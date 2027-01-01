"""Exercise the browser's actual time-series reader using a small THAPPS history."""

from pathlib import Path
import shutil
import subprocess
from unittest import TestCase, skipUnless


@skipUnless(shutil.which("node"), "Optional JavaScript test needs Node.js 20 or newer")
class DashboardRangeTests(TestCase):
    def setUp(self):
        version = subprocess.check_output(["node", "-p", "process.versions.node"], text=True)
        if int(version.split(".")[0]) < 20:
            self.skipTest("Optional JavaScript test needs Node.js 20 or newer")
        template = Path(__file__).parents[1] / "thapps" / "assets" / "network_dashboard.html"
        self.source = template.read_text(encoding="utf-8")

    def between(self, first, end):
        left = self.source.index(first)
        return self.source[left:self.source.index(end, left)]

    def run_js(self, program):
        proc = subprocess.run(
            ["node", "--input-type=module", "-"], input=program,
            encoding="utf-8", capture_output=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_range_and_clock(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("const clip=", "const finite=")
            + self.between("function clockDisplay(", "function clockAxis(")
            + self.between("const maxRawSamples=", "const fmtBytes=")
            + self.between("function chooseStep(", "function makeTask(")
            + """
            const $=()=>({clientWidth:1100}),elapsed=t=>t;
            assert.equal(chooseStep(600,325),1);
            assert.equal(chooseStep(432001,325),458);
            assert(chooseStep(432001,10000)>=Math.ceil(432001/145));
            assert.equal(clockDisplay(1,false,3600,3599),'01:00:01');
            assert.equal(clockDisplay(0,false,86390,300),'Day 1 23:59:50');
            assert.equal(clockDisplay(10,false,86390,300),'Day 2 00:00:00');
            assert.equal(clockDisplay(360820,false,21600,432000),'Day 5 10:13:40');
            """
        )

    def test_heater_table_is_a_map_readout_only(self):
        self.assertLess(self.source.index('id="heaterFlows"'), self.source.index('id="pinned"'))
        self.assertNotIn("'hTable'", self.source)
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function boundaryPoint(", "// Heat and controllers")
            + self.between("const flowMin=", "function graphValue(")
            + self.between("let heaterReport=", "// Form equipment series")
            + """
            const ids={pump:[]},plotIndex=null,updateBranchShares=()=>{};let tableRequest=0;
            const mapAt=42,at=99,el={},$=id=>(el[id]??={});
            const cancelReport=()=>{},clockDisplay=String,nice=String,finite=Number.isFinite;
            const model={heaterBoundaries:[{name:'fresh'},{name:'bypass'}]};
            const boundarySeries=['fresh','bypass','combined'].map(name=>({name,flowCell:{},volumeCell:{}}));
            let reads=0;
            const readReport=(slot,kind,t,show)=>{
              assert.equal(kind,'heat');assert.equal(t,mapAt);reads++;
              show({first:41,length:2,data:[0,6,1,2,0,4,3,5]})
            };
            updateHeaterFlows();
            assert.equal(reads,0);
            $('heaterFlows').open=true;updateHeaterFlows();
            assert.equal(reads,1);
            assert.deepEqual(heaterReport.points,[[6,2],[4,5],[10,7]]);
            assert.equal(heaterReport.t,42);
            assert.equal($('heaterFlowExport').disabled,false);
            $('heaterFlows').open=false;updateHeaterFlows();
            assert.equal(heaterReport,null);assert.equal(reads,1);
            """
        )

    def test_pair_is_read_at_one_plot_second(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function controlReport(", "async function setTime(")
            + self.between("function stepDescription(", "function decisionTip(")
            + self.between("const flowMin=", "function graphValue(")
            + self.between("function fmt(", "function percentOfTime(")
            + self.between("function valveInstant(", "function valvePoint(")
            + """
            const finite=Number.isFinite,nice=String,esc=String,tone=()=>'',clockDisplay=t=>'sec'+t;
            const metrics={},isState=()=>false,zeroFlowLmin=.0012,fields={vFlow:['Actual'],vRequest:['Requested']};
            const intervalAfter=t=>1,mapAt=7,m={id:'TMV_DEMO',mode:['automatic'],basis:['direct_ordered_list_walk'],target:[41]};
            m.ports=[{owner:m,idx:0,side:'hot',sample:[62]},{owner:m,idx:1,side:'cold',sample:[11]}];
            const data={rows:{vFlow:[[5],[1]],vRequest:[[3.22261],[2.33261]]},parts:[5],byPort:m.ports};
            const get=()=>controlReport(501,{first:501,data});
            const tip=valveFlowTip('vFlow',1,501,get());
            for(const text of ['sec501','62 °C','11 °C','5 L/min','1 L/min','5.6 L/min','41 °C target'])
                assert.ok(tip.includes(text),text);
            const request=valveFlowTip('vRequest',0,501,get());
            for(const text of ['3.2 L/min','2.3 L/min','5.6 L/min'])assert.ok(request.includes(text));
            const bin={lo:[1],hi:[5],minAt:[513],maxAt:[501]};
            assert.equal(valveInstant(bin,0,509,4.9,x=>x).t,501);
            assert.equal(valveInstant(bin,0,509,1.3,x=>x).t,513);
            bin.lo[0]=5;assert.equal(valveInstant(bin,0,509,5,x=>x).t,509);
            data.parts[0]=0;
            assert.ok(!valveFlowTip('vFlow',0,501,get()).includes('62 °C'));
            data.parts[0]=1;data.rows.vRequest=[[0],[0]];
            assert.ok(valveFlowTip('vFlow',0,501,get()).includes('Idle'));
            assert.ok(!valveFlowTip('vFlow',1,501,get()).includes('11 °C'));
            """
        )

    def test_delayed_controller_response_cannot_replace_current_point(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("const pendingReports=", "function controlReport(")
            + """
            const inRange=()=>false,plotIndex={},pageCache=new Map(),slot={},queue=[],seen=[];
            const equipmentPage=(index,kind,t)=>({base:t,first:t,length:1});
            const mapSlice=()=>new Promise(resolve=>queue.push(resolve));
            const move=t=>readReport(slot,'valve',t,p=>seen.push(p.data),()=>{},assert.fail);
            move(100);move(400);
            queue[1](400);queue[0](100);await Promise.resolve();
            assert.deepEqual(seen,[400]);
            move(900);cancelReport(slot);queue[2](900);await Promise.resolve();
            assert.deepEqual(seen,[400]);
            """
        )

    def test_auto_read_limits_for_optimised_selections(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function canAutoRead(", "function loadSelectedPlots(")
            + """
            const cost={count:416,bytes:15*1024*1024};
            // Four variables for 26 showers alongside 15 existing link series.
            assert.ok(canAutoRead(true,104,cost));
            assert.ok(canAutoRead(true,119,{count:952,bytes:64*1024*1024}));
            assert.ok(!canAutoRead(false,1,cost));
            assert.ok(!canAutoRead(true,129,cost));
            assert.ok(!canAutoRead(true,1,{...cost,count:2049}));
            assert.ok(!canAutoRead(true,1,{...cost,bytes:64*1024*1024+1}));
            """
        )

    def test_range_steps_gaps_and_extrema(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function emptyTrace(", "function recordPoint(")
            + self.between("function recordPoint(", "async function resultRange(")
            + self.between("function paintRangeBins(", "function paintOverview(")
            + """
            const finite=Number.isFinite;
            const c={rects:[],fillRect(...r){this.rects.push(r)}};
            const draw=d=>{
                const copy=structuredClone(d);
                c.rects=[];
                paintRangeBins(c,d,i=>i*10,v=>100-v*10,100);
                assert.deepEqual(d,copy);
                return c.rects.filter(r=>r[2]<2);
            };
            // A flat 6 L/min plateau starts and ends on minute boundaries.
            const d=emptyTrace("demand",0,359,60);
            [0,6,6,0,NaN,6].forEach((v,i)=>recordPoint(d,i*60,v));
            const steps=draw(d);
            assert.equal(steps.length,2);
            for(const [i,[x,y,w,h]] of steps.entries()){
                const boundary=i===0?10:30;
                assert.ok(x<boundary&&x+w>boundary&&y<=40&&y+h>=100);
            }
            // Only join disjoint neighbouring ranges. Leave empty bins alone.
            const p=emptyTrace("pressure",0,239,60);
            for(const [t,v] of [[0,5],[8,8],[60,4],[83,6],[120,2],[151,3]]){
                recordPoint(p,t,v);
            }
            const joins=draw(p);
            assert.equal(joins.length,1);
            const [x,y,w,h]=joins[0];
            assert.ok(x<20&&x+w>20&&y<=60&&y+h>=70&&h<11);
            assert.deepEqual([...p.minAt],[0,60,120,0]);
            assert.deepEqual([...p.maxAt],[8,83,151,0]);
            """
        )

    def test_extrema_and_status_across_blocks(self):
        # A peak on the first second of a new block must survive aggregation.
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function emptyTrace(", "const laneName=")
            + """
            const d=emptyTrace('demand',1,6,4), q=emptyTrace('flow',1,6,1), v=emptyTrace('vState',1,6,4);
            const records=[[2,0,2,6,0,6,0],[0,3,1,5,2,4,1],[0,0,1,2,1,0,1]];
            for(const first of [0,3,6])for(let t=first;t<=Math.min(6,first+2);t++){
              if(t>0)[d,q,v].forEach((trace,i)=>recordPoint(trace,t,records[i][t]));
            }
            assert.deepEqual([...d.lo],[0,0]);
            assert.deepEqual([...d.hi],[6,6]);
            assert.deepEqual([...d.minAt],[1,6]);
            assert.deepEqual([...d.maxAt],[3,5]);
            assert.deepEqual([...q.lo],[3,1,5,2,4,1]);
            assert.deepEqual([...v.flags],[7,3]);
            """
        )

    def test_running_units_use_elapsed_time(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function perElapsed(", "function recordPoint(")
            + self.between("const wallFactor=", "function dailyText(")
            + self.between("function plotSample(", "const plotUnit=")
            + """
            const elapsed=t=>Math.min(2*86400,t*150);
            ratePlots.add("nowLR");
            ratePlots.add("nowTWPE");
            assert.ok(Number.isNaN(plotSample("nowTWPE",0,0)));
            assert.ok(Number.isNaN(plotSample("nowLR",0,0)));
            assert.equal(plotSample("nowTWPE",48,0.5),25);
            assert.equal(plotSample("nowLR",576,2),2);
            assert.equal(plotSample("nowLR",1152,2),1);
            assert.equal(plotSample("nowTWPE",1152,48),100);
            assert.equal(plotSample("inner",1152,20),20);
            ratePlots.clear();
            assert.equal(plotSample("nowLR",1152,2),2);
            assert.equal(plotSample("nowTWPE",0,0),0);
            """
        )

    def test_convert_reports_before_grouping_extrema(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function emptyTrace(", "// Each request reads")
            + """
            // Sample 3 is a short last interval. Its total is highest, but
            // the normalised peak is at sample 1. Sample 0 has no denominator.
            const d=emptyTrace("nowTWPE",0,3,4);
            [0,0.9,1,1.25].forEach((v,t)=>{
              recordPoint(d,t,perElapsed(v,Math.min(t*3600,9000),360000));
            });
            assert.equal(d.hi[0],90);
            assert.equal(d.maxAt[0],1);
            assert.equal(d.lo[0],50);
            assert.equal(d.minAt[0],2);
            """
        )

    def test_equivalent_duration_and_rounding(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function equivalentTime(", "function fmt(")
            + """
            assert.equal(equivalentTime(NaN),'—');
            assert.equal(equivalentTime(0),'00:00:00');
            assert.equal(equivalentTime(.001/3600),'<00:00:01');
            assert.equal(equivalentTime(.5/3600),'00:00:01');
            assert.equal(equivalentTime(3599.5/3600),'01:00:00');
            assert.equal(equivalentTime(120),'120:00:00');
            assert.equal(equivalentTime(0,2),'00:00:00.00');
            assert.equal(equivalentTime(.001/3600,2),'<00:00:00.01');
            assert.equal(equivalentTime(.005/3600,2),'00:00:00.01');
            assert.equal(equivalentTime(59.995/3600,2),'00:01:00.00');
            assert.equal(equivalentTime(3599.997/3600,2),'01:00:00.00');
            assert.equal(equivalentTime(24-.001/3600,2),'24:00:00.00');
            assert.equal(equivalentTime(25.5,2),'25:30:00.00');
            assert.equal(equivalentTime(61.794115011269334,2),'61:47:38.81');
            assert.equal(equivalentTime(120,2),'120:00:00.00');
            assert.equal(equivalentTime(1012.5,0),'1012:30:00');
            """
        )

    def test_equivalent_ticks_keep_csv_units(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function equivalentTime(", "function fmt(")
            + self.between("const exposureKeys=", "function percentOfTime(")
            + self.between("const wallFactor=", "function dailyText(")
            + self.between("const plotUnit=", "function plotValue(")
            + self.between("function unitStep(", "function grid(")
            + self.between("function durationRange(", "function renderChart(")
            + """
            const fields={nowTWPE:['TWPE','eq. h'],nowD:['TWBE','eq. h']};
            const finite=Number.isFinite;
            assert.equal(plotUnit('nowTWPE'),'eq. h');
            assert.equal(displayUnit('nowTWPE'),'Eq. time');
            for(const key of ['nowTWPE','nowD','nowSrc']){
              for(const max of [0,.000001,.0001,.5,5,120,3200]){
                const [lo,hi,step]=displayRange(0,max,key);
                assert.ok(lo===0&&hi>=max&&step>0);
                const ticks=[];
                for(let i=0;i*step<=hi+step*.0001;i++)ticks.push(tick(i*step,step,key));
                assert.equal(new Set(ticks).size,ticks.length);
                assert.ok(ticks.every(x=>/^[0-9]{2,}:[0-5][0-9]:[0-5][0-9]([.][0-9]{1,2})?$/.test(x)));
              }
            }
            ratePlots.add('nowTWPE');
            assert.equal(tick(25,5,'nowTWPE'),'25');
            assert.equal(tick(25,5,'temp'),'25');
            assert.equal(displayUnit('nowTWPE'),'% elapsed');
            assert.equal(tick(25,5,'nowD'),'25:00:00');
            """
        )

    def test_daily_colour_range_with_and_without_time_series(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function perElapsed(", "function recordPoint(")
            + self.between("let treatmentCeiling=", "const capChoices=")
            + """
            const runDuration=432000,finite=Number.isFinite,nice=String;
            const metrics={fixedTreatment:{range:[0,10]}},surfaceData={limit:4};
            const historyScales={dailyTLRP:[0,20]};
            const a=dailyScale(),b=dailyScale();
            assert.equal(a.cap(),20);
            assert.ok(a.options.some(([label,v])=>v==='final'));
            treatmentCeiling='final';
            assert.equal(a.cap(),2);
            assert.equal(a.cap(),b.cap());
            treatmentCeiling='1';
            assert.equal(b.cap(),1);
            treatmentCeiling='peak';
            delete historyScales.dailyTLRP;
            assert.equal(dailyScale().cap(),2);
            metrics.fixedTreatment.range[1]=0;
            assert.ok(dailyScale().cap()>0);
            """
        )

    def test_static_treatment_is_independent_of_map_clock(self):
        self.run_js(
            'import assert from "node:assert/strict";\n'
            + self.between("function perElapsed(", "function recordPoint(")
            + self.between("const wallFactor=", "function plotSample(")
            + """
            const finite=Number.isFinite,nice=String,fmt=x=>x+' log₁₀';
            const lastReport=5,elapsed=t=>t*86400;
            let mapAt=2;
            assert.equal(mapText(10,'fixedTreatment'),'2 log₁₀/day (10 log₁₀)');
            assert.equal(mapText(10,'nowLR'),'5 log₁₀/day (10 log₁₀)');
            mapAt=0;
            assert.equal(mapText(10,'fixedTreatment'),'2 log₁₀/day (10 log₁₀)');
            assert.equal(mapText(0,'nowLR'),'— (0 log₁₀)');
            mapAt=5;
            assert.equal(mapText(10,'fixedTreatment'),mapText(10,'nowLR'));
            """
        )
