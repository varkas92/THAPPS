"""Whole-network energy and the central mixer use the exported, signed observations."""

from pathlib import Path
import shutil
import subprocess

import numpy as np
from unittest import TestCase, skipUnless

from thapps.dashboard import _add_boundary_volumes, _heater_boundaries


class BoundaryTests(TestCase):
    def test_returns_to_multiple_heaters_without_a_central_mixer(self):
        m = {"links": [{"id": k} for k in ("Feed", "A", "B", "C", "Supply")]}
        sections = _heater_boundaries(m, {
            "fresh": "Feed", "outlet": "Supply",
            "return_to_heaters": ["A", "B", "C"],
        })
        self.assertEqual([x["name"] for x in sections], ["fresh", "outlet", "return_to_heaters"])
        self.assertEqual(sections[-1]["rows"], [[1, 1], [2, 1], [3, 1]])
        # 5 s, 5 s, then a 2 s final interval. The endpoint has no duration.
        flows = np.array([[0, 0, 0, 0], [1, 1, 2, 80], [2, 2, 3, 80],
                          [3, 3, 1, 80], [6, 6, 6, 240]], dtype=float)
        totals = np.zeros(len(sections))
        _add_boundary_volumes(sections, flows, [0, 5, 10, 12], 12, totals, step=5)
        np.testing.assert_allclose(totals, [0, 1.2, 1.2])

    def test_optional_inlet_sections(self):
        m = {"links": [{"id": k} for k in ("hot", "cold", "mix", "heater", "feed")]}
        b = {"fresh": "feed", "outlet": "heater", "central_tmv_hot": "hot",
             "central_tmv_cold": "cold", "central_tmv_outlet": "mix"}
        rows = {r["name"]: r["rows"] for r in _heater_boundaries(m, b)}
        self.assertEqual(rows["central_tmv_hot"], [[0, 1]])
        self.assertEqual(rows["central_tmv_cold"], [[1, 1]])
        self.assertEqual(len(rows), 5)
        for bad in ("hot", "mix"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _heater_boundaries(m, dict(b, central_tmv_cold=bad))
        with self.assertRaises(ValueError):
            _heater_boundaries(m, dict(fresh="feed", bypass="cold", return_to_tmv="cold",
                                       outlet="hot", central_tmv_outlet="mix"))


@skipUnless(shutil.which("node"), "Optional JavaScript tests require Node.js")
class WholeNetworkTests(TestCase):
    def js(self, start, stop, assertion):
        page = Path(__file__).parents[1] / "thapps/assets/network_dashboard.html"
        text = page.read_text(encoding="utf-8")
        a = text.index(start)
        body = text[a:text.index(stop, a)]
        program = 'import assert from "node:assert/strict";\n' + body + assertion
        proc = subprocess.run(["node", "--input-type=module", "-"], input=program,
                              capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guide_and_display_precision(self):
        page = Path(__file__).parents[1] / "thapps/assets/network_dashboard.html"
        html = page.read_text(encoding="utf-8")
        guide = html.split('<dialog id="guide"', 1)[1].split('</dialog>', 1)[0]
        self.assertEqual(guide.count('id="precisionGuide"'), 1)
        reference, rest = guide.split('</details>', 1)
        self.assertIn('id="precisionGuide"', reference)
        self.assertNotIn('<h3>', reference)
        self.assertIn('0.01 L', reference)
        self.assertNotIn('0.01 L', rest)
        self.assertIn('data-requires="pumpWork"', reference)
        self.assertIn('data-requires="volume"', reference)
        self.assertIn('data-requires="heater"', reference)
        self.assertIn('data-requires="tmv"', reference)
        self.assertIn('4 decimal places for hydraulic power and 6 for cumulative hydraulic energy', reference)
        self.assertIn('5 decimal places in hours and 2 in seconds', reference)

        def section(first, after):
            i = html.index(first)
            return html[i:html.index(after, i)]

        self.js('const finite=Number.isFinite;', 'const stop=',
                section('function equivalentTime(', 'function bulkLayer(')
                + section('const energyDigits=', 'function showEnergy(')
                + """
const isState=()=>false,metrics={};
const fields={flow:['Flow','L/min'],pPower:['Power','W'],pEnergy:['Work','Wh'],
  velocity:['Velocity','m/s'],temp:['Temperature','°C'],heatIn:['Gain','kWh/m'],
  nowAge:['Mean age','h'],head:['Head','m'],fixedTreatment:['TLRP','log₁₀']};
for (const [k,v,label] of [
  ['flow',2.46,'2.5'],['flow',-0.099,'0'],['flow',-.1,'-0.1'],
  ['pPower',0.48749740546,'0.4875'],['pEnergy',0.000135415946,'0.000135'],
  ['temp',60.481252,'60.48'],['head',0.123459,'0.1235'],
  ['heatIn',1.12345678,'1.1234568'],['velocity',1.1234567,'1.12346'],
  ['fixedTreatment',1.123457,'1.1235'],['nowAge',1.1234567,'1.12346']
])assert.equal(fmt(v,k,false),label);
assert.equal(litreLabel(-0.009),'0');
assert.equal(litreLabel(.01),'0.01');
assert.equal(litreLabel(4.12345),'4.12');
assert.equal(dailyText(8.45678),'8.4568 log₁₀/day');
assert.equal(dailyText(12.45678),'12.46 log₁₀/day');
assert.equal(percentLabel(0.001),'<0.01%');
assert.equal(percentLabel(99.999),'>99.99%');
assert.equal(equivalentTime(26.5),'26:30:00');
assert.equal(formatEnergy(0.000135415946),'0.0001');
assert.equal(formatEnergy(0.000000135415946),'<0.0001');
assert.equal(formatEnergy(12.45678),'12.46');
const original={lo:Float64Array.of(0.00256789,2.46123)};
const trace=graphTrace('flow',original);
assert.deepEqual([...trace.lo],[0,2.46123]);
assert.deepEqual([...original.lo],[0.00256789,2.46123]);
""")

    def test_run_specific_explanations(self):
        self.js('function energyContext(', 'function describeReports(', """
assert.doesNotMatch(systemFlowNote(true)+systemFlowNote(false),/round|0[.]01|decimal/i);
assert.doesNotMatch(systemFlowNote(false),/expand|split|percent|branch/i);
assert.match(systemFlowNote(true),/components/);
assert.doesNotMatch(systemFlowNote(true),/two|both/i);
const pipes=energyContext(0,0,false);
assert.doesNotMatch(pipes.input+pipes.efficiency+pipes.note,/pump|heater|efficiency/i);
assert.equal(energyContext(2,0,false).note,'');
assert.match(energyContext(1,2,true).input,/all pumps/);
assert.match(energyContext(3,1,true).input,/all heaters/);
assert.match(energyContext(3,1,true).efficiency,/equipment efficiency/i);
assert.match(energyContext(3,1,false).note,/unavailable/);
const estimated=energyContext(1,1,false,true);
assert.match(estimated.note,/estimated/);
assert.doesNotMatch(estimated.note+estimated.basis,/S0|one-second|1 s|electrical|plot/i);
assert.equal(energyContext(1,2,true).basis,'solver');
assert.doesNotMatch(energyContext(1,2,true).note,/estimate/);
""")

    def test_panel_rows_follow_equipment_inventory(self):
        self.js('function energyFields(', 'const energyDigits=', """
const labels=(h,p)=>energyFields(h,p)[0][2].map(row=>row[1]);
assert.deepEqual(labels(0,0),['Heat gained from the surroundings']);
assert.equal(labels(0,1)[0],'Net hydraulic energy input from the pump');
assert.equal(labels(1,0)[0],'Heat supplied by the heater');
assert.deepEqual(labels(3,2),['Net hydraulic energy input from all pumps',
    'Heat supplied by all heaters','Heat gained from the surroundings']);
""")

    def test_pump_with_no_current_flow_keeps_its_cumulative_work(self):
        self.js('function energyBreakdown(', 'let energyRequest=', """
const finite=Number.isFinite,lastReport=12,localReport=t=>t,inRange=()=>true;
const L=[],ids={pump:['one','two'],heater:[]};
const opening={n:3,rows:{pEnergy:[0,50,50,0,0,25]}};
const read=t=>networkEnergyAt(t,null,()=>true);
assert.equal((await read(1)).pumps,0.05);
assert.equal((await read(2)).pumps,0.075);
""")

    def test_energy_units_lengths_and_missing_histories(self):
        self.js('function energyBreakdown(', 'let energyRequest=', """
const finite=Number.isFinite, lastReport=2, localReport=t=>t, inRange=()=>true;
const L=[{length_m:2,values:{heatIn:1,heatOut:2}},{length_m:0.5,values:{heatIn:3,heatOut:1}}];
const accumulated={heatToGain:{total:'heatIn'},heatToLoss:{total:'heatOut'}};
const ids={pump:['a','b'],heater:['1','2','3']};
const opening={n:3,rows:{heatToGain:[0,0.5,1,0,1,3],heatToLoss:[0,1,2,0,1,1],
    pEnergy:[0,250,750,0,1000,1250],hEnergy:[0,1,2,0,2,3,0,3,4]}};
const at=t=>networkEnergyAt(t,null,()=>true);
assert.deepEqual(await at(0),{input:0,gross:0,pumps:0,heaters:0,gain:0,loss:0});
assert.deepEqual(await at(1),{input:8.75,gross:4,pumps:1.25,heaters:6,gain:1.5,loss:2.5});
assert.deepEqual(await at(2),{input:14.5,gross:8,pumps:2,heaters:9,gain:3.5,loss:4.5});
delete opening.rows.pEnergy;
assert.equal((await at(2)).input,null);
assert.equal((await at(2)).gross,8);
ids.pump=[];ids.heater=[];
assert.deepEqual(await at(2),{input:3.5,gross:8,pumps:0,heaters:0,gain:3.5,loss:4.5});
""")

    def test_controller_history_uses_unrounded_signed_work(self):
        self.js('function energyBreakdown(', 'let energyRequest=', """
const finite=Number.isFinite,lastReport=4,inRange=()=>false;
const ids={pump:Array(10),heater:[]},opening={rows:{pEnergy:[]}};
const L=[{length_m:3,values:{heatIn:1,heatOut:2}}];
const accumulated={heatToGain:{total:'heatIn'},heatToLoss:{total:'heatOut'}};
const laneName=(key,i)=>key+i;
const index={tile:2,n:5,raw:[0,10,20],layout:new Map(Array.from({length:10},(_,i)=>['pEnergy'+i,i]))};
const mapSlice=async(index,slot,limit,parse)=>{
   assert.equal(limit,8);return parse([slot===20?-400:100])
};
const unpackPlanes=(x,h,w)=>x;
assert.deepEqual(await networkEnergyAt(4,index,()=>true),
   {input:3.5,gross:9,pumps:0.5,heaters:0,gain:3,loss:6});
await assert.rejects(networkEnergyAt(4,index,()=>false),/superseded/);
""")

    def test_mixer_both_contributors_direct_and_absent(self):
        self.js('function addMixerRows(', 'function mixerReading(', """
const section=(name,total)=>({name,ids:name,total,values:[total/10,total/2]});
const b=[section('central_tmv_outlet',9.999),section('outlet',6),
         section('return_to_tmv',3),section('bypass',1)];
addMixerRows(b);
assert.deepEqual(b[0].inlets,[1,4]);assert.equal(b[0].total,9.999);
assert.equal(b[0].inletTotal,10);assert.equal(b[4].total,4);
assert.deepEqual(systemBoundaryPoints(b,x=>x.values)[4],[0.4,2]);
const direct=[section('central_tmv_outlet',20),section('outlet',18),
   section('bypass',0),section('central_tmv_cold',6),section('central_tmv_hot',14)];
addMixerRows(direct);
assert.equal(direct.length,5);assert.equal(direct[0].inletTotal,20);
assert.deepEqual(direct[0].inlets,[4,3]);
const missing=[section('central_tmv_outlet',4),section('outlet',3)];
addMixerRows(missing);
assert.equal(missing.length,2);assert.equal(missing[0].inlets,undefined);
""")

    def test_tmv_and_independent_valves_have_distinct_flow_series(self):
        self.js("function valveSeries(", "function variableKeys(", """
const fcvCount=2,chosen={valve:new Set([0,1])},activeVars={valve:new Set(['vRequest','vState'])};
const checks=Object.fromEntries(['vFlow','vRequest'].map(k=>['var-'+k,{parentElement:{style:{}}}]));
const $=k=>checks[k];
valveOptions();
assert.ok(checks['var-vFlow'].parentElement.hidden);
assert.ok(!checks['var-vRequest'].parentElement.hidden);
for(const i of [0,1,2]){
 assert.equal(valveSeries('vRequest',i),i<2);
 assert.equal(valveSeries('vFlow',i),i===2);
 assert.ok(valveSeries('vState',i));
}
chosen.valve.add(2);valveOptions();
assert.ok(!checks['var-vFlow'].parentElement.hidden);
assert.ok(!checks['var-vRequest'].parentElement.hidden);
chosen.valve=new Set([2]);valveOptions();
assert.ok(checks['var-vRequest'].parentElement.hidden);
assert.deepEqual([...activeVars.valve].sort(),['vFlow','vState']);
""")

    def test_tmv_popup_uses_one_signed_report_and_ignores_numerical_noise(self):
        self.js("function hydraulicDifference(", "function valveFlowTip(", """
const esc=String,flowLabel=String,finite=Number.isFinite,flowMin=0.1;
for(const [actual,flag] of [[6.00001,false],[6.09999,false],[5.9,true],[6.1,true],[-6,true]]){
 const r={j:1,signed:[[90,actual,7]],value:(key,i)=>key==='vRequest'?6:0};
 assert.equal(hydraulicDifference(r,0).includes('Actual'),flag);
}
""")

    def test_optional_filter_and_network_roles_in_general_guide(self):
        page = Path(__file__).parents[1] / "thapps/assets/network_dashboard.html"
        html = page.read_text(encoding="utf-8")
        self.assertIn('id="classificationGuide"', html)
        self.assertLess(html.index('id="classificationGuide"'), html.index('<h3>Compare the maps</h3>'))
        self.assertNotIn("saved run limit", html.lower())
        self.assertNotIn("savedLimitNote", html)
        self.assertNotIn("info.limit", html)
        self.assertNotIn("surfaceData?.limit", html)
        self.assertIn("const limits=[4,12]", html)
        self.assertIn("new Option('Off · all pipes','off')", html)
        self.assertIn("new Option('Custom limit','custom')", html)
        self.assertNotIn("· run setting", html)
        self.assertIn("Actual signed (L/min)", html)
        self.assertIn("<th>Requested · L/min</th><th>Valve status</th>", html)
