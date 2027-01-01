"""Storage, transport, radial losses and restarts with a stationary pipe wall."""

import math
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.support.thermal_stability import make_context, pair_context
from tests.support.two_pipe_fixture import material_properties
from tests.support.coupled_tmvs import hierarchical_case
from thapps.inputs import apply_initial_temperatures
from thapps.temperature import (
    ThermalOptions,
    advance_heat_exchange,
    advance_thermal_interval,
    initialise_temperature,
)


OPTIONS = ThermalOptions(
    integration_method="implicit",
    separate_pipe_wall=True,
    implicit_step_control="equilibrium_scaled",
    radial=False,
    axial_conduction=False,
    axial_convection=False,
    merge_temperature_tolerance_C=None,
)


class StationaryWallChecks(unittest.TestCase):
    def test_workbook_starts_water_and_wall_together(self):
        ctx = pair_context(options=OPTIONS)
        for name, expected in (("P1", 70.), ("P2", 20.)):
            pipe = ctx.wn.get_link(name)
            self.assertEqual(pipe.temperature, expected)
            self.assertEqual(pipe.pipe_wall_temperature, expected)
            self.assertEqual(pipe.temperature_s_in, expected)
            self.assertEqual(pipe.temperature_s_ex_air, expected)
            self.assertEqual(pipe.temperature_infinity, 21.)

    def test_isolated_contact_and_parcel_subdivision(self):
        # Constant contact conductance per unit length gives a closed-form
        # solution. Vary both the response time and the parcel partition.
        from unittest.mock import patch
        import numpy as np
        from thapps.temperature import make_package

        ctx = make_context(
            {"A": (0., 0., 0.), "B": (1., 0., 0.)},
            [dict(name="L", start="A", end="B", length=1., initial=20.,
                  diameter=.0084, wall=.0008, insulation=0.)],
            options=OPTIONS,
        )
        pipe = ctx.wn.get_link("L")
        water = 1000 * 4180 * pipe.volume
        wall = 8900 * 385 * math.pi * .0008 * (.0084 + .0008)
        for start in (60., 10.):
            mean = (water * start + wall * 20.) / (water + wall)
            for z in (1e-7, .01, 1., 5., 1000.):
                conductance = z / (1 / water + 1 / wall)
                for shares in ([1.], [.6, .3999, .0001], [.02] * 50):
                    with self.subTest(start=start, z=z, parcels=len(shares)):
                        pipe.temperature = start
                        pipe.pipe_wall_temperature = 20.
                        pipe.packages = [make_package(pipe.volume * f, start, "L") for f in shares]
                        resistances = [1 / (conductance * f) for f in shares]
                        fixed = [(r, r, 0., 0., 0., 0.) for r in resistances]
                        with patch("thapps.temperature._radial_array", return_value=np.asarray(fixed)):
                            heat = advance_heat_exchange(ctx, {}, 1.)
                        self.assertEqual(heat.accepted_substeps, 1)
                        self.assertEqual(heat.rejected_substeps, 0)
                        decay = math.exp(-z)
                        expected = mean + (start - mean) * decay
                        for parcel in pipe.packages:
                            self.assertAlmostEqual(parcel["temperature"], expected, delta=1e-9)
                        self.assertAlmostEqual(
                            pipe.pipe_wall_temperature, mean + (20. - mean) * decay, delta=1e-9
                        )
                        self.assertLess(heat.maximum_balance_residual_J, 1e-7)

    def test_displace_and_reverse(self):
        for material, d, e in (("cu", 0.010, 0.001), ("pex", 0.012, 0.002)):
            for cells in (1, 4):
                for fraction in (1.0, 0.35):
                    with self.subTest(material=material, cells=cells, fraction=fraction):
                        props = material_properties()
                        props.update(
                            pex_rho=lambda t: 940.0, pex_cp=lambda t: 2200.0, pex_k=lambda t: 0.4
                        )
                        nodes = {"A": (-1, 0, 0), "B": (2, 0, 0)}
                        nodes.update({str(i): (i / cells, 0, 0) for i in range(cells + 1)})
                        pipes = [
                            dict(
                                name="hot",
                                start="A",
                                end="0",
                                diameter=1,
                                length=0.001,
                                kind="boundary",
                                source=60,
                                initial=60,
                            ),
                            dict(
                                name="cold",
                                start="B",
                                end=str(cells),
                                diameter=1,
                                length=0.001,
                                kind="boundary",
                                source=20,
                                initial=20,
                            ),
                        ]
                        names = [f"P{i}" for i in range(cells)]
                        pipes.extend(
                            dict(
                                name=name,
                                start=str(i),
                                end=str(i + 1),
                                diameter=d,
                                length=1 / cells,
                                initial=20,
                                material=material,
                                wall=e,
                                insulation=0,
                            )
                            for i, name in enumerate(names)
                        )
                        ctx = make_context(nodes, pipes, options=OPTIONS, properties=props)
                        volume = math.pi * d**2 / 4
                        ratio = math.pi * e * (d + e) / cells
                        cw = props["w_rho"](20) * props["w_cp"](20)
                        cp = props[material + "_rho"](20) * props[material + "_cp"](20) * ratio
                        links = [ctx.wn.get_link(k) for k in names]

                        def total():
                            return sum(
                                cp * p.pipe_wall_temperature
                                + sum(cw * w["temperature"] * w["volume"] for w in p.packages)
                                for p in links
                            )

                        start = total()
                        for direction in (1, -1):
                            flows = dict.fromkeys(names, direction * fraction * volume)
                            flows.update(hot=0.0, cold=0.0)
                            result = advance_thermal_interval(ctx, flows, {}, 1.0)
                            end = total()
                            net = (
                                result.source_transport_energy_J - result.demand_transport_energy_J
                            )
                            self.assertAlmostEqual(end - start, net, places=6)
                            self.assertLess(result.maximum_heat_balance_residual_J, 1e-7)
                            self.assertGreater(links[0].pipe_wall_temperature, 20.0)
                            self.assertLess(links[0].pipe_wall_temperature, 60.0)
                            start = end

    def test_axial_path_through_wall(self):
        ctx = pair_context(options=replace(OPTIONS, axial_conduction=True))
        l, r = ctx.wn.get_link("P1"), ctx.wn.get_link("P2")
        l.pipe_wall_temperature, r.pipe_wall_temperature = 70.0, 20.0
        for p in (l, r):
            p.packages[0]["temperature"] = 45.0
        step = advance_heat_exchange(ctx, {}, 1)
        self.assertGreater(step.net_heat_J["P2"], 0)
        self.assertAlmostEqual(sum(step.net_heat_J.values()), 0.0, places=8)
        self.assertLess(step.maximum_balance_residual_J, 1e-9)

    def test_two_conduction_paths_at_a_tee(self):
        # Solve the two junction temperatures as additional unknowns.
        # THAPPS eliminates both, so this also checks the branch weights.
        from unittest.mock import patch
        import numpy as np
        from scipy.linalg import expm

        nodes = {"A": (-.1, 0, 0), "J": (0, 0, 0), "B": (.2, 0, 0), "C": (0, .3, 0)}
        branches = [
            dict(name="P1", start="A", end="J", length=.1, diameter=.012, initial=65.),
            dict(name="P2", start="J", end="B", length=.2, diameter=.016, initial=15.),
            dict(name="P3", start="C", end="J", length=.3, diameter=.010, initial=28.,
                 material="pex", wall=.002),
        ]
        props = material_properties()
        props.update(pex_k=lambda t: .4, pex_rho=lambda t: 940., pex_cp=lambda t: 2200.)
        options = replace(OPTIONS, axial_conduction=True, max_temperature_change_K=100.)
        ctx = make_context(nodes, branches, options=options, properties=props)
        pipes = [ctx.wn.get_link(b["name"]) for b in branches]
        old = np.array([65., 15., 28., 40., 50., 21.])
        capacity = np.zeros(6)
        matrix = np.zeros((8, 8))

        def connect(i, j, conductance):
            matrix[i, i] += conductance
            matrix[j, j] += conductance
            matrix[i, j] -= conductance
            matrix[j, i] -= conductance

        # Positions 0–2 hold water, 3–5 hold pipe material and 6–7 are
        # massless junctions. The fixed contact resistance is 0.25 K/W.
        for i, p in enumerate(pipes):
            p.pipe_wall_temperature = old[i + 3]
            area = math.pi * p.diameter**2 / 4
            metal = math.pi * p.e_link * (p.diameter + p.e_link)
            material = p.mat_pipe
            capacity[i] = 1000 * 4180 * area * p.length
            capacity[i + 3] = (
                props[material + "_rho"](0) * props[material + "_cp"](0) * metal * p.length
            )
            connect(i, 6, .6 * area / (p.length / 2))
            connect(i + 3, 7, props[material + "_k"](0) * metal / (p.length / 2))
            connect(i, i + 3, 4.)

        # Eliminate the two massless junctions only for the exact solution
        # of the constant-property differential equations.
        reduced = matrix[:6, :6] - matrix[:6, 6:] @ np.linalg.solve(
            matrix[6:, 6:], matrix[6:, :6]
        )
        exact = expm(-reduced / capacity[:, None]) @ old

        # Independently assemble the full eight-node balance for one second.
        # Use the exact decay of an isolated pair to find the initial share.
        rhs = np.r_[capacity * old, 0., 0.]
        matrix[np.arange(6), np.arange(6)] += capacity
        for i in range(3):
            z = 4. * (1 / capacity[i] + 1 / capacity[i + 3])
            decay = math.exp(-z)
            share = ((1 - decay) / z - decay) / (1 - decay)
            connect(i, i + 3, -4. * share)
            transfer = 4. * share * (old[i] - old[i + 3])
            rhs[i] -= transfer
            rhs[i + 3] += transfer
        expected = np.linalg.solve(matrix, rhs)[:6]
        fixed = [(.3, .2, .1, 0., 0., 0.)] * 3
        with patch("thapps.temperature._radial_array", return_value=np.asarray(fixed)):
            step = advance_heat_exchange(ctx, {}, 1.)
        self.assertEqual(step.accepted_substeps, 1)
        actual = np.array([p.temperature for p in pipes] +
                          [p.pipe_wall_temperature for p in pipes])
        np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-10)
        np.testing.assert_allclose(actual, exact, rtol=0, atol=.035)
        energy = (actual - old) * capacity
        for i, p in enumerate(pipes):
            self.assertAlmostEqual(step.net_heat_J[p.name], energy[i] + energy[i+3], places=9)
        self.assertLess(abs(energy.sum()), 1e-9)

    def test_explicit_source_temperatures_are_independent_of_input_order(self):
        nodes = {"A": (-1, 0, 0), "B": (0, 1, 0), "J": (0, 0, 0), "D": (1, 0, 0)}
        pipe = dict(name="P", start="J", end="D", length=1., diameter=.012, initial=30.)
        # Exercise the thermal API directly, without the hydraulic input checks.
        for order in ("AB", "BA"):
            ports = [dict(name="in_" + n, start=n, end="J", kind="boundary",
                          length=.001, diameter=.05, initial=20., source=50.) for n in order]
            with self.subTest(order=order):
                ctx = make_context(nodes, [*ports, pipe], options=OPTIONS, source=6.)
                self.assertEqual(ctx.wn.get_node("J").temperature, 50.)
                next(p for p in ports if p["start"] == "B")["source"] = 6.
                with self.assertRaisesRegex(ValueError, "Conflicting source temperatures"):
                    make_context(nodes, [*ports, pipe], options=OPTIONS, source=6.)

    def test_surroundings_and_zero_thickness(self):
        for e in (0.001, 0.0):
            ctx = make_context(
                {"A": (0, 0, 0), "B": (1, 0, 0)},
                [
                    dict(
                        name="P",
                        start="A",
                        end="B",
                        diameter=0.01,
                        length=1.0,
                        initial=60.0,
                        ambient=20.0,
                        wall=e,
                        insulation=0,
                    )
                ],
                options=replace(OPTIONS, radial=True, implicit_step_control="absolute_change"),
            )
            heat = advance_heat_exchange(ctx, {}, 10.0)
            p = ctx.wn.get_link("P")
            self.assertTrue(20 < p.temperature < 60)
            if e:
                self.assertTrue(20 < p.pipe_wall_temperature < p.temperature)
            self.assertAlmostEqual(
                heat.net_heat_J["P"] + heat.radial_heat_out_J["P"], 0.0, places=7
            )

    def test_initial_bulk_and_wall_are_independent(self):
        _, inputs, _ = hierarchical_case()
        rows = inputs.pipes[["ID", "element_type", "initial_T_C"]].copy()
        rows["initial_pipe_wall_T_C"] = rows["initial_T_C"] + 1.5
        with TemporaryDirectory() as folder:
            path = Path(folder) / "restart.csv"
            rows.iloc[::-1].to_csv(path, index=False)
            updated = apply_initial_temperatures(inputs, path)
            self.assertTrue(
                (updated.pipes.initial_pipe_wall_T_C == rows.initial_pipe_wall_T_C).all()
            )
            rows["initial_pipe_wall_T_C"] = math.inf
            rows.to_csv(path, index=False)
            with self.assertRaises(ValueError):
                apply_initial_temperatures(inputs, path)
        ctx = pair_context(options=OPTIONS)
        ctx.pipes_df["initial_pipe_wall_T_C"] = 31.0
        initialise_temperature(ctx)
        pipe = ctx.wn.get_link("P1")
        self.assertEqual(pipe.pipe_wall_temperature, 31.0)
        self.assertEqual(pipe.temperature, 70.0)


class ExteriorHeatChecks(unittest.TestCase):
    """Keep the stationary exterior independent of the transported water history."""

    @staticmethod
    def section(*, vertical=False, wall=.0008, insulation=0., material="cu"):
        props = material_properties()
        props.update(pex_k=lambda t: .4, pex_rho=lambda t: 940., pex_cp=lambda t: 2200.)
        end = (0., 0., 1.) if vertical else (1., 0., 0.)
        return make_context(
            {"A": (0., 0., 0.), "B": end},
            [dict(name="L", start="A", end="B", length=1., initial=20., ambient=20.,
                  diameter=.0084, material=material, wall=wall, insulation=insulation)],
            options=replace(OPTIONS, radial=True), properties=props,
        )

    def test_mean_wall_against_constant_conductance_solution(self):
        # Solve the two coupled storage equations with a matrix exponential.
        # Initial water and wall temperatures differ after full displacement.
        from unittest.mock import patch
        import numpy as np
        from scipy.linalg import expm
        from thapps.temperature import make_package

        ctx = self.section()
        pipe = ctx.wn.get_link("L")
        cw = 1000 * 4180 * pipe.volume
        cp = 8900 * 385 * math.pi * .0008 * (.0084 + .0008)
        contact, exterior = 100., .25
        operator = np.array([[-contact / cw, contact / cw],
                             [contact / cp, -(contact + exterior) / cp]])
        r = np.array([[0., .009, .002, 0., 0., 0.]])
        film = np.array([exterior]), np.array([1. - .001 * exterior])
        for incoming in (6., 60.):
            with self.subTest(incoming=incoming):
                pipe.pipe_wall_temperature = 20.
                pipe.temperature = incoming
                pipe.packages = [make_package(pipe.volume, incoming, "L")]
                start = np.array([incoming - 20., 0.])
                final = expm(operator) @ start
                exact = (start - final) @ np.array([cw, cp])
                with patch("thapps.temperature._radial_array", return_value=r), \
                     patch("thapps.temperature.wall_exterior", return_value=film):
                    step = advance_heat_exchange(ctx, {}, 1.)
                self.assertEqual(step.accepted_substeps, 1)
                self.assertAlmostEqual(step.radial_heat_out_J["L"], exact, delta=.01)
                self.assertAlmostEqual(step.net_heat_J["L"], -step.radial_heat_out_J["L"], places=9)
                self.assertLess(step.maximum_balance_residual_J, 1e-9)

    def test_film_ignores_parcel_history_and_partition(self):
        from thapps.temperature import make_package

        for vertical in (False, True):
            for material, wall, insulation in (("cu", .0008, 0.), ("pex", .002, .009)):
                results = []
                for guess, shares in ((60., [1.]), (20., [.6, .3999, .0001])):
                    ctx = self.section(vertical=vertical, material=material, wall=wall,
                                       insulation=insulation)
                    pipe = ctx.wn.get_link("L")
                    pipe.temperature_s_ex_air = guess
                    pipe.temperature = 60.
                    pipe.packages = [make_package(pipe.volume * s, 60., "L") for s in shares]
                    for parcel in pipe.packages:
                        parcel["temperature_s_ex_air"] = guess
                    h = advance_heat_exchange(ctx, {"L": pipe.volume}, 1.)
                    results.append((h.radial_heat_out_J["L"], pipe.temperature,
                                    pipe.pipe_wall_temperature, pipe.temperature_s_ex_air))
                    self.assertGreater(h.radial_heat_out_J["L"], 0.)
                    self.assertTrue(20. < pipe.temperature_s_ex_air < pipe.pipe_wall_temperature)
                    for parcel in pipe.packages:
                        self.assertAlmostEqual(parcel["temperature_s_ex_air"],
                                               pipe.temperature_s_ex_air, places=10)
                for a, b in zip(*results):
                    self.assertAlmostEqual(a, b, places=9)

    def test_vertical_section_warmed_only_by_axial_conduction(self):
        def solve(parts):
            ctx = make_context(
                {str(i): (0., 0., .1 * i) for i in range(4)},
                [dict(name=str(i), start=str(i), end=str(i + 1), diameter=.0084,
                      length=.1, wall=.0008, initial=65. if i == 0 else 20.,
                      insulation=0., ambient=20.) for i in range(3)],
                options=replace(OPTIONS, radial=True, axial_conduction=True),
            )
            heat = [advance_heat_exchange(ctx, {}, 1. / parts) for _ in range(parts)]
            self.assertLess(max(h.maximum_balance_residual_J for h in heat), 1e-8)
            return [sum(h.radial_heat_out_J[k] for h in heat) for k in ("1", "2")]

        first, second = solve(1)
        fine_first, fine_second = solve(80)
        self.assertGreater(first, second)
        self.assertGreater(second, 0.)
        self.assertAlmostEqual(first, fine_first, delta=.0002)
        self.assertAlmostEqual(second, fine_second, delta=.0001)

    def test_zero_thickness_neighbour_keeps_its_series_resistance(self):
        # Without axial exchange, adding a wall-free pipe must leave both
        # independent results unchanged, even when the wall is insulated.
        pipes = [
            dict(name="A", start="0", end="1", length=1., initial=60., ambient=20.,
                 diameter=.012, wall=.001, insulation=.009),
            dict(name="B", start="1", end="2", length=1., initial=10., ambient=20.,
                 diameter=.012, wall=0., insulation=0.),
        ]
        nodes = {str(k): (float(k), 0., 0.) for k in range(3)}

        def solve(chosen):
            ctx = make_context(nodes, chosen, options=replace(OPTIONS, radial=True))
            heat = advance_heat_exchange(ctx, {}, 1.)
            self.assertLess(heat.maximum_balance_residual_J, 1e-9)
            return heat.radial_heat_out_J

        combined = solve(pipes)
        self.assertGreater(combined["A"], 0.)
        self.assertLess(combined["B"], 0.)
        for pipe in pipes:
            k = pipe["name"]
            self.assertAlmostEqual(solve([pipe])[k], combined[k], places=10)

    def test_shortened_heat_step_recalculates_the_air_film(self):
        from unittest.mock import patch
        from thapps.temperature import make_package
        from thapps.properties import wall_exterior

        ctx = self.section(vertical=True, insulation=.009)
        pipe = ctx.wn.get_link("L")
        pipe.temperature = 60.
        pipe.packages = [make_package(pipe.volume, 60., "L")]
        opts = replace(ctx.thermal_options, implicit_step_control="absolute_change",
                       max_temperature_change_K=2.)
        with patch("thapps.temperature.wall_exterior", wraps=wall_exterior) as film:
            heat = advance_heat_exchange(ctx, {"L": pipe.volume}, 1., options=opts)
        first, shorter = (call.args[1][0] for call in film.call_args_list[:2])
        self.assertGreater(first, shorter)
        self.assertGreater(shorter, 20.)
        self.assertEqual(film.call_count, heat.rejected_substeps + heat.accepted_substeps)
        self.assertGreater(heat.rejected_substeps, 0)
        self.assertGreater(heat.accepted_substeps, 1)
        self.assertLess(heat.maximum_balance_residual_J, 1e-9)
        self.assertAlmostEqual(heat.radial_heat_out_J["L"], -heat.net_heat_J["L"], places=8)


def incline(fraction, *, reverse=False, mode="volume", material="cu", diameter=.0256):
    """The centreline drops by one internal diameter within the second of three 100 mm pipes."""
    drop = diameter / (1 + fraction)
    dx = math.sqrt(0.1**2 - drop**2)
    nodes = {str(i): (i*dx, 0., -i*drop) for i in range(4)}
    nodes.update(A=(-1, 0, 0), B=(1, 0, -3*drop))
    pipes = [dict(name=side, start=node, end=end, length=.001, diameter=1,
                  kind="boundary", source=t, initial=t)
             for side, node, end, t in (("hot", "A", "0", 70.), ("cold", "B", "3", 10.))]
    names = ("upper", "crossing", "lower")
    for i, name in enumerate(names):
        a, b = str(i), str(i+1)
        if i == 1 and reverse:
            a, b = b, a
        pipes.append(dict(name=name, start=a, end=b, length=.1, diameter=diameter,
                          material=material, initial=70 if not i else 10, insulation=0))
    props = material_properties()
    props.update(pex_rho=lambda t: 940., pex_cp=lambda t: 2200., pex_k=lambda t: .4)
    opt = replace(OPTIONS, axial_conduction=True, axial_convection=True,
                  axial_convection_mode="richardson", merge_adjacent_packages=True,
                  merge_temperature_tolerance_C=.1, buoyancy_entry_zone_mode=mode,
                  inclined_run_length_m_by_link=dict.fromkeys(names,.3),
                  buoyancy_entry_zone_runs={"0": names})
    return make_context(nodes, pipes, options=opt, properties=props)


def displacement(ctx, fraction, dt=1.):
    """Prescribe a signed number of pipe volumes per transport interval."""
    pipe = ctx.wn.get_link("crossing")
    q = pipe.volume * fraction / dt
    flows = dict(hot=0., cold=0., upper=q, lower=q,
                 crossing=q if pipe.start_node_name=="1" else -q)
    return advance_thermal_interval(ctx, flows, {}, dt)


class EntranceChecks(unittest.TestCase):
    """The buoyancy boundary stays at a physical position during transport."""

    def test_fixed_cut_and_extreme_fractions(self):
        for fraction in (.0000001, .0001, .6005, .9999, .9999999):
            for reverse in (True, False):
                with self.subTest(fraction=fraction, reverse=reverse):
                    ctx = incline(fraction, reverse=reverse)
                    link = ctx.wn.get_link("crossing")
                    self.assertAlmostEqual(link.entry_volume / link.volume, fraction, places=12)
                    self.assertEqual(link.entry_upper_node, "1")
                    self.assertEqual(ctx.wn.get_link("upper").entry_volume, link.volume)
                    self.assertEqual(ctx.wn.get_link("lower").entry_volume, 0.)
                    self.assertEqual(ctx.wn.num_pipes, 5)
                    self.assertEqual(ctx.wn.num_nodes, 6)
                    for flow in (0., .35, -.9, 0., 1.2, -.2):
                        result = displacement(ctx, flow)
                        parts = link._entry_sections
                        top = parts[int(reverse)]
                        self.assertIsNone(top.high_node[0])
                        self.assertIsNotNone(parts[int(not reverse)].high_node[0])
                        self.assertAlmostEqual(
                            sum(p["volume"] for p in top.packages), link.entry_volume, places=15
                        )
                        self.assertAlmostEqual(sum(p.length for p in parts), link.length)
                        self.assertAlmostEqual(sum(p.volume for p in parts), link.volume)
                        self.assertEqual(set(result.net_heat_J), {"upper", "crossing", "lower"})
                        self.assertLess(result.maximum_heat_balance_residual_J, 1e-8)
                        self.assertLess(result.heat_substeps, 20)

    def test_transport_resolution_and_fifths_of_a_second(self):
        # Retain either 0.01% section but avoid stores below transport precision.
        for f in (0., 1e-11, .0001, .9999, 1 - 1e-11, 1.):
            for reverse in (True, False):
                with self.subTest(fraction=f, reverse=reverse):
                    ctx = incline(f, reverse=reverse, diameter=.01)
                    ctx.thermal_options = replace(ctx.thermal_options, radial=True)
                    pipe = ctx.wn.get_link("crossing")
                    keep = f in (.0001, .9999)
                    self.assertEqual(pipe._entry_sections is not None, keep)
                    expected = (f if keep else float(f > .5)) * pipe.volume
                    for flow in (.3, .7, -.2, .0001, 0.):
                        step = displacement(ctx, flow, dt=.2)
                        self.assertAlmostEqual(pipe.entry_volume, expected, places=16)
                        self.assertLess(step.maximum_heat_balance_residual_J, 1e-7)
                        self.assertLess(step.heat_substeps, 20)
                        self.assertTrue(all(9.9999 <= p["temperature"] <= 70.0001
                                            for p in pipe.packages))

    def test_energy_conservation_and_direction_invariance(self):
        import numpy as np

        for mat in ("cu", "pex"):
            histories = []
            for reverse in (True, False):
                ctx = incline(.0001, reverse=reverse, material=mat)
                pipes = [p for _, p in ctx.wn.pipes() if p.thermal_kind == "pipe"]
                parts = [s for p in pipes for s in (p._entry_sections or (p,))]
                wall_capacity = ctx.interpolators[mat+"_rho"](20)*ctx.interpolators[mat+"_cp"](20)

                def total():
                    water = sum(v["temperature"]*v["volume"]*4.18e6 for p in pipes
                                for v in p.packages)
                    wall = sum(math.pi*p.e_link*(p.diameter+p.e_link)*p.length*
                               wall_capacity*p.pipe_wall_temperature for p in parts)
                    return water + wall

                values = []
                for q in (0., .0001, .3, 1.3, -.1, -1.1, 0., .6, -.04):
                    before = total()
                    step = displacement(ctx, q)
                    self.assertAlmostEqual(
                        total()-before,
                        step.source_transport_energy_J-step.demand_transport_energy_J,
                        places=6,
                    )
                    self.assertAlmostEqual(sum(step.net_heat_J.values()), 0., places=8)
                    values.append([p.temperature for p in pipes] +
                                  [p.pipe_wall_temperature for p in pipes])
                histories.append(values)
            np.testing.assert_allclose(*histories, atol=1e-8, rtol=0)

    def test_merging_and_split_histories(self):
        from thapps.temperature import make_package, normalise_packages

        ctx = incline(.6005)
        p = ctx.wn.get_link("crossing")
        p.packages = [make_package(p.volume, 37., p.name)]
        p.packages[0].update(water_age_s=9., indicator_history=((1., 2., 3., 4.),))
        normalise_packages(p, ctx, stagnant=True)
        self.assertEqual(len(p.packages), 2)
        for part in p.packages:
            self.assertEqual(part["water_age_s"], 9.)
            self.assertEqual(part["indicator_history"], ((1., 2., 3., 4.),))
        p.packages[0]["temperature"] = 55.
        normalise_packages(p, ctx, stagnant=True)
        self.assertEqual([v["temperature"] for v in p.packages], [55., 37.])
        self.assertAlmostEqual(p.temperature, .6005*55 + .3995*37)

    def test_equal_temperatures_keep_distinct_histories_at_the_cut(self):
        from thapps.indicators import HISTORY, ZERO, IndicatorTracker

        # The inlet and the pipe just upstream supply water at the same
        # temperature. Only the original water carries the tagged history.
        tag = ((8., 8., 4., 4.),)
        settings = dict(
            wall_cardinal_C=[15., 38., 45.], bulk_cardinal_C=[15., 38., 45.],
            inactivation=dict(temperature_C=[80., 90.], log10_per_s=[1., 2.]),
            domains=dict.fromkeys(("upper", "crossing", "lower"), "hot_water_distribution"),
        )
        for fraction in (.0001, .5, .6005, .9999):
            for reverse in (False, True):
                for sign in (1, -1):
                    with self.subTest(fraction=fraction, reverse=reverse, sign=sign):
                        ctx = incline(fraction, reverse=reverse)
                        ctx.indicators = IndicatorTracker(ctx, settings)
                        supply = ctx.wn.get_link("upper" if sign > 0 else "lower")
                        supply.packages[0].update(water_age_s=10., indicator_history=tag)
                        # Move one full upstream volume and enough fresh
                        # water for the front to reach the fixed boundary.
                        f = fraction if sign > 0 else 1 - fraction
                        displacement(ctx, sign * (1 + f))
                        near, far = ctx.wn.get_link("crossing").packages
                        self.assertEqual(near[HISTORY], ZERO)
                        self.assertEqual(far[HISTORY], tag)
                        self.assertAlmostEqual(near["water_age_s"], (1 + f/2)/(1 + f), places=9)
                        self.assertAlmostEqual(far["water_age_s"], 11., places=9)

    def test_adjacent_merge_follows_the_inlet_in_both_inp_orientations(self):
        from thapps.temperature import make_package, normalise_packages

        # Both pairs differ by less than 0.1 K, but all three span 0.16 K.
        # The first pair from the inlet must be the one that merges.
        for reverse in (False, True):
            for direction in (1, -1):
                ctx = incline(.6, reverse=reverse)
                pipe = ctx.wn.get_link("crossing")
                pipe.start_node_packages = "1" if direction > 0 else "2"
                parcels = [make_package(pipe.volume * share, t, pipe.name)
                           for share, t in ((.2, 20.), (.2, 20.08), (.2, 20.16), (.4, 10.))]
                pipe.packages = parcels[::direction]
                normalise_packages(pipe, ctx)
                expected = ([20.04, 20.16, 10.] if direction > 0 else [10., 20.12, 20.])
                self.assertEqual(len(pipe.packages), len(expected))
                for parcel, temperature in zip(pipe.packages, expected):
                    self.assertAlmostEqual(parcel["temperature"], temperature)

    def test_natural_boundary_preserves_legacy_run(self):
        for fraction in (0., 1.):
            ctx = incline(fraction)
            old = incline(fraction, mode="whole_cell")
            self.assertIsNone(ctx.wn.get_link("crossing")._entry_sections)
            for q in (0., .4, -.9, 0.):
                self.assertEqual(displacement(ctx,q).net_heat_J,displacement(old,q).net_heat_J)

    def test_snapshot_restarts_both_sides_and_handles_reversed_inp(self):
        from thapps.temperature import entry_temperatures
        import pandas as pd

        ctx = incline(.6005)
        displacement(ctx, .7)
        for _ in range(4):
            displacement(ctx, 0.)
        records = [dict(ID=name, element_type=p.thermal_kind, initial_T_C=p.temperature,
                        initial_pipe_wall_T_C=getattr(p, "pipe_wall_temperature", p.temperature),
                        **entry_temperatures(p)) for name, p in ctx.wn.pipes()]
        restored = incline(.6005, reverse=True)
        _, template, _ = hierarchical_case()
        stub = replace(template, pipes=restored.pipes_df)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "snapshot.csv"
            pd.DataFrame(records).to_csv(path, index=False)
            restored.pipes_df = apply_initial_temperatures(stub, path).pipes
            initialise_temperature(restored)
            for k,v in entry_temperatures(ctx.wn.get_link("crossing")).items():
                self.assertAlmostEqual(v, entry_temperatures(restored.wn.get_link("crossing"))[k])
            changed = incline(.4)
            changed.pipes_df = restored.pipes_df
            with self.assertRaisesRegex(ValueError, "entrance has moved"):
                initialise_temperature(changed)
            pd.DataFrame(records).drop(columns="initial_entry_wall_T_C").to_csv(path,index=False)
            with self.assertRaisesRegex(ValueError, "Incomplete entrance"):
                apply_initial_temperatures(stub,path)
