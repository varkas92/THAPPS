"""Developer checks for the distributed school example. No simulations are started."""

import csv
import json
import math
import unittest
from pathlib import Path
from types import SimpleNamespace

from examples.school import config as cfg
from examples.school.feasibility.run import (
    Observe, design_load, prepare_design, product_notes, waiting_time,
)
from thapps.inputs import load_network_properties, network_heaters

CASES = ("S0", "S1", "S2", "S3", "S4X", "S5X", "S6X")
AUTOMATIC_TAPS = {"B1", "B2", "B3", "B5", "B8", "B9", "B11"}
COLD_ONLY_TAPS = {"B4", "B6", "B7", "B12"}
UNUSED = {"B10", "S5", "S6", "S17", "S18", "S20", "S23", "S24", "T5"}


def workbook(case, workflow):
    root = cfg.SCHOOL / "inputs" / case.lower()
    return load_network_properties(root / f"network_properties_{workflow}.xlsx")


class ReferenceWorkbooks(unittest.TestCase):
    """Verify the study design independently of ordinary case preparation."""

    def test_study_inputs(self):
        self.assertEqual(tuple(cfg.CASES), CASES)
        common = None
        for case in CASES:
            with self.subTest(case=case):
                assessment = workbook(case, "assessment")
                design = workbook(case, "feasibility")
                # Initial temperatures follow each protocol. Compare the physical
                # installation, room temperatures and mixer connections separately.
                ignore = ["initial_T_C", "notes"]
                self.assertTrue(
                    assessment.pipes.drop(columns=ignore).equals(design.pipes.drop(columns=ignore)),
                    f"{case} geometry, material, heater or ambient data differ between workflows",
                )
                self.assertTrue(design.valves.supplies.equals(assessment.valves.supplies))
                self.check_design(case, design)
                self.check_assessment(case, assessment)
                demand = assessment.patterns.drop(columns="P_CIRC")
                outlets = assessment.valves.drop(index="TMV_CENTRAL")
                if common is None:
                    common = (demand, outlets)
                self.assertTrue(demand.equals(common[0]), f"{case} demand patterns differ")
                self.assertTrue(outlets.equals(common[1]), f"{case} outlet settings differ")

    def check_design(self, case, design):
        pipes = design.pipes
        heaters = pipes.loc[pipes.element_type == "heater"]
        self.assertFalse(heaters.empty)
        self.assertTrue((heaters.heater_T_C == (60 if case in {"S5X", "S6X"} else 70)).all())
        if case != "S0":
            temperatures = [26, 21, 21, 21]
            if case not in {"S1", "S2"}:
                temperatures[1:3] = [(0.5*23.8 + 0.4*23)/0.9, (0.1*23 + 0.5*21.8 + 0.3*21)/0.9]
            route = ["C0008-C_TECH_BOUNDARY", "C_TECH_BOUNDARY-S1C001",
                     "S1C001-S1C002", "S1C002-S1C003"]
            for name, expected in zip(route, temperatures):
                self.assertAlmostEqual(pipes.at[name, "room_T_C"], expected, delta=1e-8, msg=name)
        self.check_mixers(case, design.valves)
        self.assertTrue((design.valves["mode"] == "automatic").all())
        self.assertEqual(set(design.valves.index[design.valves.index.str.startswith("TMV_B")]),
                         {f"TMV_B{i}" for i in range(1, 13)})
        for i in range(1, 13):
            self.assertEqual(design.valves.at[f"TMV_B{i}", "target_T_C"], 38)
            self.assertEqual(tuple(design.valves.at[f"TMV_B{i}", "supplies"]), (f"B{i}",))
        rates = design.patterns.drop(columns="P_CIRC")
        self.assertEqual(len(rates.columns), 44)
        self.assertTrue((abs(rates * 60000 - 6) < 1e-8).all().all())
        self.assertEqual(set((design.patterns["P_CIRC"] * 60000).round(7)),
                         {4.3333333 if case == "S0" else 2.8})

    def check_mixers(self, case, valves):
        self.assertEqual(valves.at["TMV_CENTRAL", "target_T_C"], 59 if case.endswith("X") else 66)
        self.assertEqual(valves.at["TMV_CENTRAL", "mode"], "automatic")
        for i in range(1, 7):
            self.assertEqual(valves.at[f"TMV_LOCAL_{i}", "target_T_C"], 38)
            self.assertEqual(valves.at[f"TMV_LOCAL_{i}", "mode"], "automatic")

    def check_assessment(self, case, assessment):
        patterns = assessment.patterns
        self.assertEqual(patterns.index[-1], 432000)
        self.assertEqual(set(patterns.columns[(patterns == 0).all()]), UNUSED)
        expected = {4.3333333 if case == "S0" else 2.8}
        if case == "S6X":
            expected.add(0.0)
        self.assertEqual(set((patterns["P_CIRC"] * 60000).round(7)), expected)
        valves = assessment.valves
        self.check_mixers(case, valves)
        for tap in AUTOMATIC_TAPS:
            self.assertEqual(valves.at["TMV_" + tap, "mode"], "automatic")
            self.assertEqual(valves.at["TMV_" + tap, "target_T_C"], 25)
        for tap in COLD_ONLY_TAPS:
            self.assertEqual(valves.at["TMV_" + tap, "mode"], "full_cold")


class ReferenceNetworks(unittest.TestCase):
    """Check the reference pipe dimensions and central inlet against the INP."""

    def check_orientation(self, case, model):
        """Compare every thermal angle with the independent metre-based map."""
        from thapps.temperature import SimulationContext, initialise_temperature

        file = cfg.SCHOOL / "maps" / "layouts" / f"{case.lower()}.json"
        geometry = json.loads(file.read_text(encoding="utf-8"))
        xyz = {n["ID"]: (n["x_m"], n["y_m"], n["z_m"]) for n in geometry["nodes"]}
        ctx = SimulationContext(
            model.network, model.inputs.pipes, 1, 1, model.simulation.interpolators,
            cfg.AXIAL_CONVECTION_FACTOR, {}, model.simulation.source_temperature_C,
            thermal_options=model.thermal,
        )
        initialise_temperature(ctx, demand_nodes=model.inputs.patterns.columns)
        self.check_heater_volumes(case, ctx)
        for name, pipe in model.network.pipes():
            if pipe.thermal_kind not in {"pipe", "heater"}:
                continue
            start = xyz[pipe.start_node_name]
            end = xyz[pipe.end_node_name]
            if pipe.thermal_kind == "pipe":
                for node, point in ((pipe.start_node, start), (pipe.end_node, end)):
                    actual = (*(v / cfg.MAP_UNITS_PER_METRE for v in node.coordinates),
                              node.elevation)
                    self.assertLess(math.dist(actual, point), 1e-6, msg=f"{case} {name}")
                self.assertAlmostEqual(pipe.length, math.dist(start, end), delta=1e-6)
                self.assertGreaterEqual(pipe.pipe_length, pipe.exposed_length - 1e-9)
                self.assertGreaterEqual(pipe.exposed_length, pipe.length - 1e-9)
                if case != "S0" and "G1_S1_" in name:
                    self.assertAlmostEqual(pipe.pipe_length, 8., msg=name)
            span = math.dist(start[:2], end[:2])
            angle = math.atan2(abs(end[2] - start[2]), span)
            self.assertAlmostEqual(pipe.theta, angle, delta=1e-7, msg=f"{case} {name}")

    def check_losses_and_supply(self, case, model):
        """Keep the school simplification on each port exactly once."""
        valves = dict(model.network.valves())
        mixer_ports = {k: v for k, v in valves.items() if k.startswith(("VH_", "VC_"))}
        self.assertEqual(len(mixer_ports), 38)
        for name, valve in mixer_ports.items():
            self.assertEqual(valve.minor_loss, 10, name)
            incoming = model.network.get_links_for_node(valve.start_node_name, flag="INLET")
            self.assertEqual(len(incoming), 1, name)
            self.assertEqual(model.network.get_link(incoming[0]).minor_loss, 0, name)

        service = {n: p for n, p in model.network.pipes() if math.isclose(p.diameter, .0721)}
        metres = 0 if case == "S0" else 28.8 if case in ("S1", "S2") else 89.2
        self.assertAlmostEqual(sum(p.length for p in service.values()), metres, places=6)
        for name in service:
            row = model.inputs.pipes.loc[name]
            self.assertEqual(row.pipe_material, "cu", name)
            self.assertAlmostEqual(row.e_pipe_m, .002, msg=name)
            self.assertAlmostEqual(row.e_insulator_m, .009, msg=name)
        if service:
            if case in ("S1", "S2"):
                last, previous = "S1_ENTRY_FLOOR-S1_ENTRY_TOP", 1.
            else:
                last, previous = "C0236-C0235", 0.16
            self.assertAlmostEqual(service[last].minor_loss, previous + .2 * (72.1 / 60)**4)
            if case in ("S3", "S4X", "S5X", "S6X"):
                self.assertAlmostEqual(service["C0235-C0234"].minor_loss, .16)
                self.assertAlmostEqual(model.network.get_link("C0237-C0236").diameter, .060)
        # Reference losses are attached to the pipe entering each tee under
        # the expected supply direction. INP start and end order may differ.
        if case in ("S0", "S1", "S2"):
            elbow = "C0155-C0004" if case == "S0" else "HT0134-C0004"
            tee = "FM_L009" if case == "S2" else "FM_L008"
            positions = {elbow: 1, "FM_L001": 0, tee: 2}
        else:
            positions = {"S3E043-C0011": 2.16, "C0230-C0011": .16,
                         "C0012-C0240": 2.08, "C0241-C0012": .08,
                         "C0014-C0241": 2, "C0242-C0014": .08,
                         "C0013-C0242": 2, "C0015-C0013": 2,
                         "C0009-C0015": 2, "S1C004-C0009": 0,
                         "C0006-C0194": 2, "C0193-C0006": 0}
        for name, expected in positions.items():
            self.assertAlmostEqual(model.network.get_link(name).minor_loss, expected, msg=name)
        for row in waiting_time(model):
            self.assertLessEqual(row["arrival_s"], 30, row["fixture"])

    def test_return_insulation_and_cold_feed(self):
        """Check the study choices separately from the user-facing scripts."""
        for case in CASES:
            with self.subTest(case=case):
                path = cfg.SCHOOL / "maps" / "layouts" / f"{case.lower()}.json"
                links = json.loads(path.read_text(encoding="utf-8"))["links"]
                returns = {r["ID"] for r in links
                           if r["element_type"] == "pipe" and "return" in r["route"].lower()}
                self.assertEqual(len(returns), 31 if case == "S0" else 28)
                model = prepare_design(case, 1)
                for key in returns:
                    pipe = model.inputs.pipes.loc[key]
                    self.assertAlmostEqual(pipe.e_insulator_m, .020 if case == "S0" else .040)
                    self.assertAlmostEqual(model.network.get_link(key).diameter, .020)
                if case not in ("S1", "S2"):
                    continue
                names = (["C0012-C0240"] + [f"C{i:04d}-C{i-1:04d}" for i in range(240, 230, -1)]
                         + ["C0230-C0011"])
                section = [model.network.get_link(n) for n in names]
                self.assertAlmostEqual(sum(p.length for p in section), 58.5)
                for p in section:
                    self.assertAlmostEqual(p.diameter, .016)
                    self.assertAlmostEqual(model.inputs.pipes.at[p.name, "e_pipe_m"], .001)
                    self.assertAlmostEqual(model.inputs.pipes.at[p.name, "e_insulator_m"], .006)
                self.assertAlmostEqual(model.network.get_link("C0232-C0231").minor_loss, .16)

    def test_common_network_for_exploratory_controls(self):
        def body(case):
            path = cfg.SCHOOL / "inputs" / case / "network.inp"
            return path.read_text(encoding="utf-8").split("[JUNCTIONS]", 1)[1]

        for case in ("s4x", "s5x", "s6x"):
            self.assertEqual(body(case), body("s3"), case)

    def check_heater_volumes(self, case, ctx):
        """Count every member once, including the return connection to the third heater."""
        expected_litres = {"HWH_1": 1975, "HWH_2": 2500, "HWH_3": 2500}
        heaters = network_heaters(ctx)
        self.assertEqual({h["id"] for h in heaters}, set(expected_litres), case)
        for heater in heaters:
            name = heater["id"]
            self.assertAlmostEqual(1000 * heater["volume_m3"], expected_litres[name],
                                   delta=1e-6, msg=f"{case} {name}")

    def test_school_geometry(self):
        import networkx as nx

        for case in CASES:
            with self.subTest(case=case):
                model = prepare_design(case, cfg.CHECK_SECONDS, phase="max_hot")
                self.assertEqual(len(model.pressure), 44)
                self.assertEqual(len(waiting_time(model)), 38)
                self.assertEqual(product_notes(model), [])
                self.check_orientation(case, model)
                self.check_losses_and_supply(case, model)
                graph = nx.DiGraph()
                for key, pipe in model.network.pipes():
                    graph.add_edge(pipe.start_node_name, pipe.end_node_name, link=key)
                start = "C0007" if case in ("S0", "S1") else "C0006"
                nodes = nx.shortest_path(graph, start, "CIN_TMV_CENTRAL")
                inlet = [graph[a][b]["link"] for a, b in zip(nodes, nodes[1:])]
                self.assertEqual(len(inlet), 30 if case in ("S0", "S1") else 39)
                diameter = 32 if case in {"S0", "S1", "S2"} else 51
                for name in inlet + ["VC_TMV_CENTRAL"]:
                    actual = model.network.get_link(name).diameter * 1000
                    self.assertAlmostEqual(actual, diameter, delta=1e-7, msg=name)
                for name in inlet:
                    self.assertEqual(model.inputs.pipes.at[name, "pipe_material"], "cu")
                    self.assertTrue(model.inputs.pipes.at[name, "insulation_product"])

    def test_waiting_time_uses_the_selected_flow(self):
        model = prepare_design("S3", cfg.CHECK_SECONDS, phase="max_hot")

        def times():
            return {r["fixture"]: r["arrival_s"] for r in waiting_time(model)}

        original = times()
        model.design_flows_L_min["B1"] = 5
        edited = times()
        self.assertAlmostEqual(edited["B1"], original["B1"] * 6 / 5, delta=2e-6)
        self.assertEqual(edited["B2"], original["B2"])


class EditableProtocol(unittest.TestCase):
    """Check changes to the workbook in memory, leaving the supplied files intact."""

    def test_design_load_uses_individual_flows_and_targets(self):
        inputs = workbook("S3", "feasibility")
        fixtures = list(inputs.patterns.columns.drop("P_CIRC"))
        inputs.patterns["B1"] = 5 / 60000
        inputs.valves.at["TMV_B1", "target_T_C"] = 36
        inputs.valves.at["TMV_CENTRAL", "target_T_C"] = 62
        for phase in cfg.PHASES:
            with self.subTest(phase=phase):
                prepared, modes, rates = design_load(inputs, fixtures, phase, 120)
                expected = 0 if phase == "circulation_only" else 5
                self.assertAlmostEqual(prepared.patterns.at[0, "B1"] * 60000, expected)
                self.assertAlmostEqual(rates["B1"], 5)
                self.assertEqual(prepared.valves.at["TMV_CENTRAL", "target_T_C"], 62)
                self.assertEqual(prepared.patterns.index[-1], 120)
                model = SimpleNamespace(
                    phase=phase, duration=120, pressure=dict.fromkeys(fixtures), velocity={},
                    design_flows_L_min=rates, inputs=prepared, modes=modes,
                )
                obs = Observe(None, model)
                mode = "full_cold" if phase == "max_cold" else "automatic"
                self.assertEqual(obs.tap_settings["TMV_B1"], (mode, 36))
                self.assertEqual(modes["TMV_LOCAL_1"], "automatic")
        self.assertAlmostEqual(inputs.patterns.at[0, "B1"] * 60000, 5)
        self.assertEqual(inputs.valves.at["TMV_B1", "mode"], "automatic")

    def test_changed_flow_still_reports_pressure_velocity_and_temperature(self):
        """Feed one synthetic observation to the real feasibility reporter."""
        from collections import defaultdict

        inputs = workbook("S3", "feasibility")
        fixtures = list(inputs.patterns.columns.drop("P_CIRC"))
        inputs.patterns["B1"] = 5 / 60000
        inputs.valves.at["TMV_B1", "target_T_C"] = 36
        prepared, modes, rates = design_load(inputs, fixtures, "max_hot", 120)
        model = SimpleNamespace(
            phase="max_hot", duration=120, pressure=dict.fromkeys(fixtures, 10.0),
            velocity={"pipe": 1.5}, design_flows_L_min=rates, inputs=prepared, modes=modes,
        )
        report = Observe(None, model)
        flows = {n: q / 60000 for n, q in rates.items()}
        hydraulics = SimpleNamespace(
            fixture_requests_m3_s=flows, node_demand_m3_s=flows,
            node_pressure_m=defaultdict(lambda: 30.0, B1=8.0),
            link_velocity_m_s={"pipe": 1.7}, link_flow_m3_s=defaultdict(float),
            warnings=[], pump_requests_m3_s={},
        )
        outlets = {
            n: SimpleNamespace(mode=mode, target_T_C=target, hot_setting_m3_s=0.0)
            for n, (mode, target) in report.tap_settings.items()
        }
        report(SimpleNamespace(
            time_s=0, substeps=1, substep_index=0, issues=[], hydraulics=hydraulics,
            mixers=outlets, network=SimpleNamespace(get_node=lambda n: SimpleNamespace(temperature=36.0)),
        ))
        self.assertEqual(report.pstats["B1", "full"]["violations"], 1)
        self.assertEqual(report.pstats["B2", "full"]["violations"], 0)
        self.assertEqual(report.vstats["pipe", "full"]["violations"], 1)
        self.assertEqual(report.temperatures["B1"], [36.0])
        self.assertEqual(report.flow_flags, 0)


class AutomaticNetworkSettings(unittest.TestCase):
    """Exercise the example and small networks independent of the school IDs."""

    def _check_mixer_supplies(self, model):
        """Compare the declared mixer users with the school's physical paths."""
        import networkx as nx

        network = model.network
        valves = model.inputs.valves
        graph = nx.DiGraph()
        graph.add_nodes_from(network.node_name_list)
        for link_id, pipe in network.pipes():
            if model.inputs.pipes.at[link_id, "element_type"] != "pipe":
                continue
            a, b = pipe.start_node_name, pipe.end_node_name
            graph.add_edge(a, b)
            if not pipe.check_valve:
                graph.add_edge(b, a)

        # A parent mixer supplies the hot port of its child in this example.
        # Stop at the next valve, heater or pump to avoid counting users twice.
        ports = {m: network.get_link("VH_" + m).start_node_name for m in valves.index}
        pumps = {k: link.start_node_name for k, link in network.pumps()}
        for mixer, users in valves.supplies.items():
            reached = nx.descendants(graph, mixer) | {mixer}
            actual = set(model.pressure) & reached
            actual.update(m for m, node in ports.items() if node in reached)
            actual.update(k for k, node in pumps.items() if node in reached)
            self.assertEqual(set(users), actual, (model.name, mixer))

    def test_reference_assignments(self):
        # Frozen reference tables are read only by this test.
        from examples.school.school_example_utilities.cases import prepare_case

        for case in CASES:
            with self.subTest(case=case):
                file = Path(__file__).parent / "school_reference" / f"{case.lower()}.csv"
                with file.open(encoding="utf-8-sig", newline="") as stream:
                    rows = list(csv.DictReader(stream))
                model = prepare_case(case, 1)
                self._check_mixer_supplies(model)
                self.assertEqual(len(rows), len(model.domains))
                self.assertEqual({r["ID"]: r["domain"] for r in rows}, model.domains)
                self.assertEqual({r["ID"]: float(r["maximum_velocity_m_s"])
                                  for r in rows if r["maximum_velocity_m_s"]}, model.velocity)
                paths = {}
                lengths = {}
                for r in rows:
                    if r["upper_node"]:
                        paths.setdefault(r["upper_node"], []).append((int(r["order"]), r["ID"]))
                        lengths[r["ID"]] = float(r["inclined_run_length_m"])
                descents = {node: tuple(k for _, k in sorted(chain)) for node, chain in paths.items()}
                self.assertEqual(descents, model.thermal.buoyancy_entry_zone_runs)
                self.assertEqual(lengths, model.thermal.inclined_run_length_m_by_link)
                layout = case if case in ("S0", "S1", "S2") else "S3"
                self.assertEqual({"HWH_3__outlet": f"HP_{layout}_N012"}, model.reset_outlets)
                design = prepare_design(case, 1, phase="max_hot")
                self._check_mixer_supplies(design)
                for key in ("domains", "roles", "velocity", "reset_outlets", "thermal"):
                    self.assertEqual(getattr(model, key), getattr(design, key), (case, key))

    def test_schedule_only_comparison(self):
        from examples.school.school_example_utilities.cases import prepare_case

        base, timed, extra = (prepare_case(case, cfg.FIVE_DAYS_S) for case in ("S3", "S6X", "S7X"))
        self._check_mixer_supplies(extra)
        self.assertEqual(extra.simulation.hashes["inp"], base.simulation.hashes["inp"])
        self.assertEqual(extra.simulation.hashes["network_properties"],
                         base.simulation.hashes["network_properties"])
        self.assertEqual(extra.simulation.hashes["schedule_workbook"],
                         timed.simulation.hashes["network_properties"])
        self.assertEqual(extra.thermal, base.thermal)
        self.assertEqual(extra.domains, base.domains)
        self.assertEqual(extra.velocity, base.velocity)
        self.assertTrue(extra.inputs.valves.equals(base.inputs.valves))
        snapshot = cfg.SCHOOL / "inputs/s7x/S7X_friday_0600_bulk.csv"
        self.assertEqual(extra.simulation.paths["initial_temperature_file"], snapshot.resolve())
        self.assertTrue(extra.inputs.pipes.drop(columns="initial_T_C").equals(
            base.inputs.pipes.drop(columns="initial_T_C")))
        with snapshot.open(encoding="utf-8-sig", newline="") as handle:
            records = list(csv.DictReader(handle))
        self.assertEqual(len(records), 1045)
        self.assertEqual({float(r["snapshot_time_s"]) for r in records}, {86400})
        for row in records:
            self.assertAlmostEqual(extra.inputs.pipes.loc[row["ID"], "initial_T_C"],
                                   float(row["initial_T_C"]), places=10)
        self.assertFalse(extra.inputs.pipes.initial_T_C.equals(base.inputs.pipes.initial_T_C))
        self.assertTrue(extra.inputs.patterns.drop(columns="P_CIRC").equals(
            base.inputs.patterns.drop(columns="P_CIRC")))
        pump = extra.inputs.patterns["P_CIRC"]
        self.assertTrue(pump.equals(timed.inputs.patterns["P_CIRC"]))
        self.assertEqual((pump != base.inputs.patterns["P_CIRC"]).sum(), 8)
        changes = pump[pump.ne(pump.shift())]
        self.assertEqual(changes.index.tolist(), [0, 43200, 86400, 129600, 345600, 388800, 432000])
        for value, expected in zip(changes, (2.8, 0, 2.8, 0, 2.8, 0, 2.8)):
            self.assertAlmostEqual(value * 60000, expected)
        with self.assertRaises(ValueError):
            prepare_case("S7X", 1, phase="max_hot")

    @staticmethod
    def network(reverse_check=False, cycle=False):
        import pandas as pd
        import wntr

        wn = wntr.network.WaterNetworkModel()
        wn.add_reservoir("source", base_head=35.0, coordinates=(-1, 0))
        for i, name in enumerate(("start", "middle", "end")):
            wn.add_junction(name, elevation=2-i, coordinates=(100*i, 0))
        wn.add_pipe("supply", "source", "start")
        wn.add_pipe("one", "start", "middle", length=math.sqrt(2))
        wn.add_pipe("two", "end", "middle", length=math.sqrt(2), check_valve=reverse_check)
        if cycle:
            wn.add_pipe("bypass", "start", "end")
        return wn, SimpleNamespace(
            pipes=pd.DataFrame({"element_type": "pipe"}, index=wn.pipe_name_list),
            valves=pd.DataFrame(columns=["supplies"]),
            patterns=pd.DataFrame({"end": [0.0]}),
        )

    def test_reverse_digitisation_and_zero_draw(self):
        from thapps.inputs import classify_network

        wn, inputs = self.network()
        result = classify_network(wn, inputs)
        result.require_complete()
        self.assertEqual(set(result.domains.values()), {"cold_water_distribution"})
        self.assertEqual(set(result.domains), set(wn.pipe_name_list))
        self.assertFalse(result.reset_outlets)

    def test_one_way_barrier_and_explicit_override(self):
        from thapps.inputs import classify_network

        wn, inputs = self.network(reverse_check=True)
        result = classify_network(wn, inputs)
        with self.assertRaisesRegex(ValueError, "two"):
            result.require_complete()
        with self.assertRaisesRegex(ValueError, "Invalid role"):
            classify_network(wn, inputs, role_overrides={"absent": "cold_main"})
        self.assertIn("two", result.unresolved)

    def test_meshed_path_reports_ambiguity(self):
        from thapps.inputs import classify_network

        wn, inputs = self.network(cycle=True)
        result = classify_network(wn, inputs)
        self.assertIn("meshed", result.unresolved["bypass"])
        overrides = dict.fromkeys(wn.pipe_name_list, "cold_main")
        changed = classify_network(wn, inputs, role_overrides=overrides,
                                   domain_overrides={"two": "hot_water_distribution"})
        changed.require_complete()
        self.assertEqual(changed.domains["two"], "hot_water_distribution")
        self.assertEqual(changed.roles["two"], "cold_main")

    def test_inclined_chain_and_boundaries(self):
        from thapps.temperature import detect_inclined_runs

        wn, inputs = self.network()
        def grouped():
            return detect_inclined_runs(wn, inputs, plan_units_per_metre=100)
        lengths, groups = grouped()
        self.assertEqual(groups, {"start": ["one", "two"]})
        self.assertAlmostEqual(lengths["two"], 2*math.sqrt(2), places=12)
        wn.get_node("end").coordinates = (200, 20)
        self.assertEqual(grouped(), ({}, {}))
        wn.get_node("end").coordinates = (200, 0)
        wn.get_link("two").diameter *= 1.5
        self.assertEqual(grouped(), ({}, {}))
        wn.get_link("two").diameter = wn.get_link("one").diameter
        wn.add_junction("side")
        wn.add_pipe("tee", "middle", "side")
        inputs.pipes.loc["tee", "element_type"] = "pipe"
        self.assertEqual(grouped(), ({}, {}))
        with self.assertRaises(ValueError):
            detect_inclined_runs(wn, inputs, plan_units_per_metre=0)


class SchoolProgressChecks(unittest.TestCase):
    def test_parcels_per_link_includes_heaters_and_stagnant_pipes(self):
        from examples.school.school_example_utilities.cases import format_parcel_counts, parcel_counts

        pipe = SimpleNamespace(thermal_kind="pipe", packages=[{}, {}], flow=0.)
        heater = SimpleNamespace(thermal_kind="heater", packages=[{}])
        boundary = SimpleNamespace(thermal_kind="boundary", packages=[{}])
        network = SimpleNamespace(pipes=lambda: enumerate([pipe, heater, boundary, SimpleNamespace()]))
        counts = parcel_counts(network)
        self.assertEqual(counts, {"parcels": 3, "links": 2, "parcels_per_link": 1.5})
        self.assertEqual(format_parcel_counts(counts), "3 parcels / 2 links (1.50 per link)")
        pipe.packages.append({})
        self.assertEqual(parcel_counts(network)["parcels_per_link"], 2.0)

    def test_empty_network_has_no_mean(self):
        from examples.school.school_example_utilities.cases import format_parcel_counts, parcel_counts

        counts = parcel_counts(SimpleNamespace(pipes=lambda: iter(())))
        self.assertIsNone(counts["parcels_per_link"])
        self.assertEqual(format_parcel_counts(counts), "0 parcels / 0 links")


class SchoolContributionChecks(unittest.TestCase):
    """Reference checks for the four supplementary runs in the school example."""

    def test_comparison_announces_startup_once_before_validation(self):
        import subprocess
        import sys

        script = cfg.SCHOOL / "analysis" / "run.py"
        process = subprocess.run(
            [sys.executable, "-B", str(script), "--validate"],
            check=True, capture_output=True, text=True,
        )
        lines = process.stdout.splitlines()
        self.assertTrue(lines[0].startswith("Loading THAPPS"))
        self.assertEqual(sum(line.startswith("Loading THAPPS") for line in lines), 1)
        self.assertTrue(lines[1].startswith("S0:"))
        self.assertIn("Inputs checked. No simulations started.", lines)
        self.assertFalse(any(line.startswith("Results:") for line in lines))

    def test_paired_layouts_and_operating_conditions(self):
        from examples.school.analysis import run

        settings = run.study_settings()
        expected = {
            "S0": ("S0", 4.333333333333, 20),
            "A_lower_flow": ("S0", 2.8, 20),
            "B_relocated": ("S1", 2.8, 20),
            "S1": ("S1", 2.8, 40),
        }
        self.assertEqual(list(run.CASES), list(expected))
        for parent, size in (("S0", 31), ("S1", 28)):
            record = settings[parent]
            self.assertAlmostEqual(record["school_day_L"], 4292)
            self.assertEqual(len(record["pipes"]), size)
            # Cross-check the INP paths independently against the named map routes.
            layout = cfg.SCHOOL / "maps" / "layouts" / f"{parent.lower()}.json"
            links = json.loads(layout.read_text(encoding="utf-8"))["links"]
            ids = {x["ID"] for x in links if x["element_type"] == "pipe"
                   and "return" in x["route"].lower()}
            self.assertEqual(set(record["pipes"]), ids)
            base = workbook(parent, "assessment")
            original = base.pipes.copy()
            schedule = base.patterns.copy()
            for name, (layout_name, rate, thickness) in expected.items():
                if parent != layout_name:
                    continue
                case = run.diagnostic_inputs(SimpleNamespace(inputs=base), settings, name)
                actual = case.patterns
                self.assertEqual(actual.index[-1], 172800)
                self.assertTrue((abs(actual.P_CIRC * 60000 - rate) < 1e-8).all())
                taps = actual.drop(columns="P_CIRC")
                self.assertTrue(taps.loc[taps.index < run.DAY].equals(
                    schedule.loc[schedule.index < run.DAY].drop(columns="P_CIRC")
                ))
                self.assertTrue((taps.loc[run.DAY:] == 0).all().all())
                self.assertIn(run.DAY, taps.index)
                reference = original.copy()
                reference.loc[sorted(ids), "e_insulator_m"] = thickness / 1000
                self.assertTrue(case.pipes.equals(reference))
                self.assertIs(case.valves, base.valves)
                self.assertTrue(base.pipes.equals(original))
                self.assertTrue(base.patterns.equals(schedule))

    def test_weights_and_strict_report_boundaries(self):
        from tempfile import TemporaryDirectory
        from examples.school.analysis import run

        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            run.write_json(folder / "indicator_summary.json", dict(
                complete=True, duration_s=172800, report_frames=172801,
                E_ext_J=10800000, Q_r_gross_J=18000000,
            ))
            series = folder / "indicator_timeseries.csv"
            with series.open("w", encoding="utf-8") as f:
                f.write("time_s,E_ext_J,Q_r_gross_J\n")
                for t in range(172801):
                    a, b = min(t, 86400), max(0, t - 86400)
                    f.write(f"{t},{(a+2*b)*3600000/86400},{(2*a+3*b)*3600000/86400}\n")
            result = run.two_day_energy(folder)
            self.assertEqual(result["external_energy_input"], (1, 2, 7))
            self.assertEqual(result["gross_radial_heat_exchange"], (2, 3, 12))
            with series.open("a", encoding="utf-8") as f:
                f.write("172800,10800000,18000000\n")
            with self.assertRaises(ValueError):
                run.two_day_energy(folder)
            series.write_text("time_s,E_ext_J,Q_r_gross_J\n0,0,0\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                run.two_day_energy(folder)

    def test_shares_use_the_estimated_reduction_and_preserve_adverse_changes(self):
        from examples.school.analysis import run

        values = {
            name: {key: (v / 5, v / 5, v) for key in run.ENERGY}
            for name, v in zip(run.CASES, (100, 102, 84, 80), strict=True)
        }
        rows = list(run.contributions(values))
        self.assertEqual([r[-1] for r in rows], [-10, 90, 20] * 2)
        values["S1"] = values["S0"]
        self.assertTrue(all(r[-1] is None for r in run.contributions(values)))


class FixedLocationScreen(unittest.TestCase):
    def test_strict_rate_and_duration(self):
        from thapps.indicators import screened_hot_peak

        exposure = {"cold": 700., "excluded": 300., "eligible": 100.}
        zones = dict.fromkeys(exposure, "hot_water_distribution")
        zones["cold"] = "cold_water_distribution"
        for days in (1, 5):
            treatment = {"cold": 0., "excluded": 4 * days, "eligible": 4 * days - .01}
            seconds = days * 86400
            self.assertEqual(screened_hot_peak(exposure, treatment, zones, seconds, 4),
                             (100., "eligible"))
            self.assertEqual(screened_hot_peak(exposure, treatment, zones, seconds, 12),
                             (300., "excluded"))
            self.assertEqual(screened_hot_peak(exposure, treatment, zones, seconds, .8),
                             (None, None))
            self.assertEqual(screened_hot_peak(exposure, treatment, zones, 0, 4),
                             (None, None))


class SchoolBatchChecks(unittest.TestCase):
    """Check school configuration changes without prescribing them in the launcher."""

    def test_scheduled_case_inherits_base_exceptions(self):
        from unittest.mock import patch

        from examples.school.school_example_utilities.cases import prepare_case

        key = "C0000-C0096"
        with (
            patch.dict(cfg.DOMAIN_OVERRIDES, {"S3": {key: "production"}}),
            patch.dict(cfg.VELOCITY_OVERRIDES_M_S, {"S3": {key: 1.75}}),
        ):
            extra = prepare_case("S7X", 10)
            self.assertEqual(extra.domains[key], "production")
            self.assertEqual(extra.velocity[key], 1.75)
            with patch.dict(cfg.VELOCITY_OVERRIDES_M_S, {"S7X": {key: 1.8}}):
                self.assertEqual(prepare_case("S7X", 10).velocity[key], 1.8)
            self.assertEqual(cfg.VELOCITY_OVERRIDES_M_S["S3"][key], 1.75)

    def test_indicator_settings_checked_before_assessment_only(self):
        from unittest.mock import patch

        from examples.school.school_example_utilities.cases import prepare_case

        with patch.dict(cfg.INDICATORS, {"surface_bins_per_C": -1}):
            with self.assertRaisesRegex(ValueError, "surface_bins_per_C"):
                prepare_case("S3", 60)
            self.assertIsNotNone(prepare_case("S3", 60, "circulation_only"))

    def test_archive_with_indicators_disabled_and_incomplete_indicator_files(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from zipfile import ZipFile

        from examples.school.assessment.run import review_archive

        with TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "S7X" / "run"
            run.mkdir(parents=True)
            (run / "run_summary.json").write_text('{"metadata": {}}', encoding="utf-8")
            (run.parent / "resolved_links.csv").write_text("ID\n", encoding="utf-8")
            (root / "batch_status.json").write_text("{}", encoding="utf-8")
            archive = root / "School_S7X_review.zip"
            with patch.dict(cfg.INDICATORS, {"enabled": True}):
                with self.assertRaises(FileNotFoundError):
                    review_archive(root, ["S7X"])
                self.assertFalse(archive.exists())
            with patch.dict(cfg.INDICATORS, {"enabled": False}):
                review_archive(root, ["S7X"])
            with ZipFile(archive) as saved:
                self.assertEqual(set(saved.namelist()), {
                    "batch_status.json", "S7X/resolved_links.csv", "S7X/run/metadata.json"
                })
                self.assertIsNone(saved.testzip())


class DesignMapSections(unittest.TestCase):
    """Compare physical lengths even when the two meshes differ."""

    @staticmethod
    def pipe(a, b, diameter=20, insulation=20, domain="hot_water_distribution"):
        return [[a, b], diameter, insulation, domain, "route", math.dist(a, b)]

    def compare(self, old, new):
        from examples.school.maps.build import pairs

        return pairs({"S0": {"links": old}, "S1": {"links": new}})[0]

    def test_subdivision_reversal_and_partial_overlap(self):
        def at(t):
            return (t, 2*t, -2*t)

        old = {"A": self.pipe(at(0), at(3)), "B": self.pipe(at(3), at(5))}
        new = {
            "C": self.pipe(at(2), at(1)),
            "D": self.pipe(at(4), at(2), insulation=40),
            "E": self.pipe(at(4), at(6), diameter=32, domain="production"),
        }
        result = self.compare(old, new)
        self.assertEqual(result["summary"]["metres"], {
            "matched": 12, "routeOld": 3, "routeNew": 3,
            "diameter": 3, "insulation": 6, "domain": 3,
        })
        shared = {(a, b): flags for a, b, flags, _ in result["rows"] if a and b}
        self.assertEqual(shared, {("A", "C"): [], ("A", "D"): ["insulation"],
                                  ("B", "D"): ["insulation"], ("B", "E"): ["diameter", "domain"]})
        for index, case in enumerate((old, new)):
            for name, link in case.items():
                lengths = [math.dist(*row[3]) for row in result["rows"] if row[index] == name]
                self.assertAlmostEqual(sum(lengths), link[5])

    def test_crossing_touching_and_projection_only(self):
        old = {"A": self.pipe((0, 0, 0), (2, 0, 0))}
        new = {
            "A": self.pipe((0, 0, 1), (2, 0, 1)),
            "B": self.pipe((1, -1, 0), (1, 1, 0)),
            "C": self.pipe((2, 0, 0), (3, 0, 0)),
        }
        self.assertEqual(self.compare(old, new)["summary"]["matched"], 0)

    def test_split_vertical_pipe(self):
        old = {"A": self.pipe((2, 5, 4), (2, 5, 0))}
        new = {"B": self.pipe((2, 5, 0), (2, 5, 3)), "C": self.pipe((2, 5, 3), (2, 5, 4))}
        lengths = self.compare(old, new)["summary"]["metres"]
        self.assertEqual(lengths["matched"], 4)
        self.assertEqual(sum(lengths.values()), 4)

    def test_overlapping_returns_in_school_layouts(self):
        from examples.school.maps.build import ends, point

        def returns(case, route):
            layout = cfg.SCHOOL / "maps/layouts" / f"{case.lower()}.json"
            data = json.loads(layout.read_text(encoding="utf-8"))
            points = {row["ID"]: point(row) for row in data["nodes"]}
            pipes = workbook(case, "assessment").pipes
            return {
                line["ID"]: self.pipe(
                    *ends(line, points), diameter=1000 * line["diameter_m"],
                    insulation=1000 * pipes.at[line["ID"], "e_insulator_m"]
                )
                for line in data["links"] if line["route"] == route
            }

        old = returns("S0", "circulation_return")
        new = returns("S1", "approved_left_return")
        result = self.compare(old, new)
        self.assertAlmostEqual(result["summary"]["metres"]["matched"], 67.5)
        self.assertAlmostEqual(result["summary"]["metres"]["insulation"], 67.5)
        for a, b, flags, _ in result["rows"]:
            if a and b:
                self.assertEqual(flags, ["insulation"])
                self.assertEqual((old[a][2], new[b][2]), (20, 40))


class SchoolMapTreatment(unittest.TestCase):
    def test_only_fixed_location_tlrp_is_a_map_variable(self):
        from examples.school.maps.build import TEMPLATES, read_json

        metrics = read_json(TEMPLATES / "presentation.json")["metrics"]
        self.assertEqual(
            {k for k, v in metrics.items() if "TLRP" in v["label"]}, {"fixedTreatment"}
        )
        self.assertTrue({"bulkD", "bulkSrc"} <= metrics.keys())
        self.assertEqual(metrics["fixedTreatment"]["field"], "TLRP_location_log10")

    def test_transport_uses_the_corresponding_twbe_peak(self):
        from examples.school.maps.build import _add_paired_tlrp

        row = {
            "D_peak_TLRP_D_log10": "0", "D_peak_TLRP_full_log10": "11.2",
            "src_peak_TLRP_D_log10": "1.6", "src_peak_TLRP_full_log10": "4.7",
        }
        times = {"bulkD": 15, "bulkSrc": 37}
        values = {"fixedTreatment": 21}
        _add_paired_tlrp(row, values, times)
        self.assertEqual(values, {
            "fixedTreatment": 21, "lrD": 0, "lrFullD": 11.2, "lrSrc": 1.6, "lrFullSrc": 4.7,
        })
        self.assertEqual([times[k] for k in ("lrD", "lrFullD", "lrSrc", "lrFullSrc")],
                         [15, 15, 37, 37])
