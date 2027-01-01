import math
import unittest
from types import SimpleNamespace

import numpy as np
import wntr

from thapps.inputs import mesh_lengths
from thapps.temperature import (
    SimulationContext,
    ThermalOptions,
    _buoyancy_entry_zone_links,
    advance_heat_exchange,
    initialise_temperature,
    detect_inclined_runs,
    pipe_section_lengths,
)
from tests.support.two_pipe_fixture import material_properties, pipe_properties


def context(lengths, mode='whole_cell'):
    w=wntr.network.WaterNetworkModel();s=0.
    w.add_junction('N0',elevation=2.,coordinates=(0.,0.))
    for i,L in enumerate(lengths,1):
        s+=L;w.add_junction(f'N{i}',elevation=2.-s*.7,coordinates=(s*math.sqrt(1-.7**2),0.))
        # Alternate native orientation must not affect the heat-direction chain.
        a,b=(f'N{i-1}',f'N{i}')if i%2 else(f'N{i}',f'N{i-1}')
        w.add_pipe(f'P{i}',a,b,length=L,diameter=.01,roughness=1.5e-6)
    opt=ThermalOptions(buoyancy_entry_zone_runs={'N0':tuple(w.pipe_name_list)},
        inclined_run_length_m_by_link=dict.fromkeys(w.pipe_name_list,s),buoyancy_entry_zone_mode=mode)
    return SimpleNamespace(wn=w,thermal_options=opt)


class OrientationChecks(unittest.TestCase):
    """Check the angle used by the heat-transfer and buoyancy calculations."""

    def geometry(self, scale, grouped):
        network = wntr.network.WaterNetworkModel()
        # Each diagonal spans 0.5 m in plan and drops 0.5 m.
        for i in range(3):
            network.add_junction(
                f"N{i}", elevation=2 - 0.5 * i, coordinates=(0.3 * i * scale, 0.4 * i * scale)
            )
        for i in (1, 2):
            network.add_pipe(
                f"P{i}", f"N{i-1}", f"N{i}", length=math.hypot(0.5, 0.5),
                diameter=0.02, roughness=1.5e-6,
            )
        # P1 may have a specified reference length. P2 always stands alone.
        options = ThermalOptions(
            orientation_map_units_per_metre=scale,
            inclined_run_length_m_by_link={"P1": 1.5} if grouped else {},
        )
        ctx = SimulationContext(
            network, pipe_properties(), 1, 1, material_properties(), 0.00025,
            {}, 6.0, thermal_options=options,
        )
        initialise_temperature(ctx)
        return network

    def test_ordinary_and_grouped_pipes_share_the_plan_scale(self):
        for scale in (1.0, 100.0, 1000.0):
            for grouped in (False, True):
                with self.subTest(scale=scale, grouped=grouped):
                    network = self.geometry(scale, grouped)
                    for name, pipe in network.pipes():
                        self.assertAlmostEqual(pipe.theta, math.pi / 4, places=12, msg=name)
                        self.assertEqual(pipe.high_node, [pipe.start_node_name])
                        self.assertAlmostEqual(pipe.length, math.sqrt(0.5))
                    self.assertEqual(network.get_node("N2").elevation, 1)
                    self.assertAlmostEqual(network.get_node("N2").coordinates[0], 0.6 * scale)

    def test_invalid_plan_scale(self):
        for scale in (0, -1, float("nan"), float("inf"), True):
            with self.subTest(scale=scale), self.assertRaises(ValueError):
                ThermalOptions(orientation_map_units_per_metre=scale)


class StraightPipeChecks(unittest.TestCase):
    """Sections for radial heat transfer and inclined buoyancy calculations."""

    def model(self, points, *, scale=1., reverse=False):
        import pandas as pd

        wn = wntr.network.WaterNetworkModel()
        for i, (x, y, z) in enumerate(points):
            wn.add_junction(f"N{i}", elevation=z, coordinates=(scale * x, scale * y))
        for i in range(1, len(points)):
            a, b = f"N{i-1}", f"N{i}"
            if reverse and i % 2 == 0:
                a, b = b, a
            wn.add_pipe(f"P{i}", a, b, length=math.dist(points[i-1], points[i]) or 1.,
                        diameter=.02, roughness=1.5e-6)
        props = pipe_properties().iloc[[0] * len(wn.pipe_name_list)].copy()
        props["ID"] = wn.pipe_name_list
        props.set_index("ID", drop=False, inplace=True)
        return wn, SimpleNamespace(pipes=props, patterns=pd.DataFrame())

    def test_inclusive_turn_and_independence_of_digitisation(self):
        for angle in (0., 0.8, 1., 1.001, 2., 11.25, 22.5, 90., 179.):
            for backwards in (False, True):
                a = math.radians(angle)
                wn, data = self.model([(0, 0, 0), (1, 0, 0),
                                       (1 + math.cos(a), math.sin(a), 0)], reverse=backwards)
                # Use recorded lengths even when the drawing has another scale.
                wn.get_link("P1").length = 1.7
                wn.get_link("P2").length = 2.3
                inside, outside = pipe_section_lengths(wn, data.pipes)
                self.assertEqual(inside, outside)
                self.assertEqual(inside["P1"], 4.0 if angle <= 1 else 1.7)
                self.assertEqual(inside["P2"], 4.0 if angle <= 1 else 2.3)

    def test_turn_in_elevation_and_scaled_descents(self):
        for angle in (.75, 1.25):
            a = math.radians(45 + angle)
            b = math.sqrt(.5)
            pts = [(0, 0, 2), (b, 0, 2 - b), (b + math.cos(a), 0, 2 - b - math.sin(a))]
            wn, inputs = self.model(pts, scale=100, reverse=True)
            lengths, groups = detect_inclined_runs(wn, inputs, plan_units_per_metre=100)
            self.assertEqual(bool(groups), angle <= 1.)
            standard = ThermalOptions.for_network(wn, inputs, 100)
            self.assertEqual(standard.inclined_run_length_m_by_link, lengths)
            self.assertEqual(standard.buoyancy_entry_zone_mode, "volume" if groups else "exact")
            self.assertEqual(set(standard.buoyancy_entry_zone_runs), set(groups))
            options = ThermalOptions(
                orientation_map_units_per_metre=100, inclined_run_length_m_by_link=lengths,
                buoyancy_entry_zone_runs=groups, buoyancy_entry_zone_mode="whole_cell",
            )
            ctx = SimulationContext(wn, inputs.pipes, 1, 1, material_properties(),
                                    0.00025, {}, 6., thermal_options=options)
            initialise_temperature(ctx)
            self.assertAlmostEqual(wn.get_link("P1").pipe_length, 2. if angle <= 1 else 1.)
            self.assertAlmostEqual(wn.get_link("P1").theta, math.pi / 4)
            self.assertAlmostEqual(wn.get_link("P2").theta, a)

    def test_cumulative_turns_and_coordinate_rounding(self):
        a = np.radians(np.arange(21) * .5)
        turns = np.c_[np.cos(a), np.sin(a), np.zeros(len(a))]
        points = np.vstack((np.zeros(3), .1 * np.cumsum(turns, axis=0)))
        wn, inputs = self.model(points, reverse=True)
        inside, _ = pipe_section_lengths(wn, inputs.pipes)
        self.assertEqual(set(inside), set(wn.pipe_name_list))
        self.assertLess(max(inside.values()), .51)
        # The same 0.1 m lengths in a straight line rounded to one millimetre.
        points = np.round(np.arange(22)[:, None] * np.array([.06028, .07014, .038227]), 3)
        wn, inputs = self.model(points, reverse=True)
        inside, _ = pipe_section_lengths(wn, inputs.pipes)
        self.assertEqual(len(set(inside.values())), 1)
        self.assertAlmostEqual(inside["P1"], sum(p.length for _, p in wn.pipes()))

    def test_union_and_change_of_covering(self):
        wn, data = self.model([(0, 0, z) for z in (0, 1, 2, 3)])
        wn.get_link("P1").minor_loss = .08
        data.pipes.at["P1", "e_insulator_m"] = 0.
        inside, outside = pipe_section_lengths(wn, data.pipes)
        self.assertEqual(inside, dict.fromkeys(wn.pipe_name_list, 3.))
        self.assertEqual(outside, {"P1": 1., "P2": 2., "P3": 2.})
        # A change to the actual internal pipe must split both sections.
        data.pipes.at["P3", "pipe_material"] = "pex"
        inside, outside = pipe_section_lengths(wn, data.pipes)
        self.assertEqual(inside, {"P1": 2., "P2": 2., "P3": 1.})
        self.assertEqual(outside, dict.fromkeys(wn.pipe_name_list, 1.))

    def test_branches_draws_devices_and_missing_geometry(self):
        points = [(0, 0, 0), (1, 0, 0), (2, 0, 0)]
        for reason in ("tee", "demand", "emitter", "scheduled", "closed", "check valve",
                       "vertices", "coincident", "internal diameter", "wall", "heater", "valve"):
            wn, data = self.model(points)
            p = wn.get_link("P1")
            if reason == "tee":
                wn.add_junction("side", coordinates=(1, 1))
                wn.add_pipe("arm", "N1", "side")
            elif reason == "demand":
                wn.get_node("N1").add_demand(.001, None)
            elif reason == "emitter":
                wn.get_node("N1").emitter_coefficient = .001
            elif reason == "scheduled":
                data.patterns["N1"] = [0.]
            elif reason == "closed":
                p.initial_status = "Closed"
            elif reason == "check valve":
                p.check_valve = True
            elif reason == "vertices":
                p.vertices = [(.5, .25)]
            elif reason == "coincident":
                wn.get_node("N0").coordinates = (1., 0.)
            elif reason == "internal diameter":
                p.diameter *= 2
            elif reason == "wall":
                data.pipes.at["P1", "e_pipe_m"] *= 2
            elif reason == "heater":
                data.pipes.at["P1", "element_type"] = "heater"
            elif reason == "valve":
                wn.add_junction("side", coordinates=(1, 1))
                wn.add_valve("valve", "N1", "side", valve_type="FCV", initial_setting=.001)
            with self.subTest(reason=reason):
                inside, outside = pipe_section_lengths(
                    wn, data.pipes, demand_nodes=data.patterns.columns
                )
                self.assertEqual(inside["P2"], 1.)
                self.assertEqual(outside["P2"], 1.)
                if reason == "heater":
                    self.assertNotIn("P1", inside)

    def test_reinitialisation_rebuilds_scaled_sections_at_an_outlet(self):
        wn, data = self.model([(0, 0, 0), (1, 0, 1), (2, 0, 2)], scale=100.)
        ctx = SimulationContext(
            wn, data.pipes, 1, 1, material_properties(), .00025, {}, 6.,
            thermal_options=ThermalOptions(orientation_map_units_per_metre=100.)
        )
        initialise_temperature(ctx)
        for _, pipe in wn.pipes():
            self.assertAlmostEqual(pipe.theta, math.pi / 4)
            self.assertAlmostEqual(pipe.pipe_length, math.sqrt(8.))
        step = advance_heat_exchange(ctx, {"P1": 0., "P2": 0.}, 1.)
        for name in ("P1", "P2"):
            self.assertTrue(math.isfinite(step.radial_heat_out_J[name]))
            self.assertGreater(step.radial_heat_out_J[name], 0.)
        initialise_temperature(ctx, demand_nodes=["N1"])
        self.assertAlmostEqual(wn.get_link("P1").pipe_length, math.sqrt(2.))
        initialise_temperature(ctx)
        self.assertAlmostEqual(wn.get_link("P1").pipe_length, math.sqrt(8.))
        self.assertAlmostEqual(wn.get_link("P1").exposed_length, math.sqrt(8.))


class MinimumMeshChecks(unittest.TestCase):
    def test_short_remainder_joins_previous_and_total_is_preserved(self):
        self.assertEqual(mesh_lengths(.1145,.1),[.1145])
        for length in np.linspace(.1,5.,201):
            cells=mesh_lengths(float(length),.1)
            self.assertGreaterEqual(min(cells),.1-1e-9)
            self.assertAlmostEqual(math.fsum(cells),length,places=12)
            self.assertLess(max(cells),.2+1e-9)

    def test_short_physical_span_needs_explicit_builder_decision(self):
        with self.assertRaises(ValueError):mesh_lengths(.0145,.1)
        for bad in (0.,-1.,float('nan'),True):
            with self.assertRaises(ValueError):mesh_lengths(bad,.1)

    def test_whole_cell_cutoff_does_not_propagate_to_following_cells(self):
        ctx=context([.1145,.1,.1])
        self.assertEqual(_buoyancy_entry_zone_links(ctx),{'P1'})
        d=ctx.wn._buoyancy_entry_zone_diagnostics[0]
        self.assertAlmostEqual(d['theoretical_entry_length_m'],.01/.7)
        self.assertAlmostEqual(d['effective_entry_length_m'],.1145)
        self.assertLess(d['mesh_extension_m'],.1145)

    def test_old_exact_mode_still_requires_exact_cutoff(self):
        with self.assertRaises(ValueError):_buoyancy_entry_zone_links(context([.1145,.1],'exact'))
        for mode in ('exact','whole_cell'):
            ctx=context([.01/.7,.1],mode)
            self.assertEqual(_buoyancy_entry_zone_links(ctx),{'P1'})

    def test_bad_geometry_does_not_get_silently_reclassified(self):
        ctx=context([.1145,.1]);ctx.wn.get_link('P2').diameter=.02
        with self.assertRaises(ValueError):_buoyancy_entry_zone_links(ctx)
        ctx=context([.1145,.1]);ctx.wn.get_node('N2').coordinates=(2.,2.)
        with self.assertRaises(ValueError):_buoyancy_entry_zone_links(ctx)

if __name__=='__main__':unittest.main()
