"""Front timing, instantaneous junction mixing and source-free circulation."""

import unittest
from dataclasses import replace

import numpy as np

from tests.support.thermal_stability import make_context, pair_context
from thapps.temperature import (
    ThermalOptions,
    _mix,
    _Stream,
    advance_heat_exchange,
    advance_thermal_interval,
    make_package,
    normalise_packages,
    prepare_packages,
    suppressed_convection_diagnostics,
)

NO_HEAT = ThermalOptions(radial=False, axial_conduction=False, axial_convection=False)


class TransportChecks(unittest.TestCase):
    def test_adjacent_groups_preserve_pockets_and_limit_each_unmerged_temperature_range(
        self,
    ):
        ctx = pair_context(options=replace(NO_HEAT, merge_adjacent_packages=True))
        pipe = ctx.wn.get_link("P1")
        values = [20, 20.06, 20.12, 70, 20, 20.02]
        pipe.packages = [
            make_package(pipe.volume / len(values), t, pipe.name) for t in values
        ]
        normalise_packages(pipe, ctx)
        self.assertEqual(len(pipe.packages), 4)
        self.assertAlmostEqual(pipe.packages[0]["temperature"], 20.03)
        self.assertAlmostEqual(pipe.packages[1]["temperature"], 20.12)
        self.assertEqual(pipe.packages[2]["temperature"], 70)
        self.assertAlmostEqual(pipe.temperature, np.mean(values))

    def test_adjacent_coarsening_can_be_disabled_and_conserves_closed_system_energy(
        self,
    ):
        ctx = pair_context(options=replace(NO_HEAT, merge_adjacent_packages=True))
        pipe = ctx.wn.get_link("P1")
        values = np.linspace(20, 21, 1001)
        pipe.packages = [
            make_package(pipe.volume / len(values), float(t), pipe.name) for t in values
        ]
        normalise_packages(pipe, ctx)
        self.assertLessEqual(len(pipe.packages), 11)
        self.assertAlmostEqual(pipe.temperature, 20.5, places=10)
        ctx.thermal_options = replace(
            ctx.thermal_options, merge_temperature_tolerance_C=None
        )
        pipe.packages = [
            make_package(pipe.volume / len(values), float(t), pipe.name) for t in values
        ]
        normalise_packages(pipe, ctx)
        self.assertEqual(len(pipe.packages), 1001)

    def test_closed_loop_rotates_old_water_without_a_source_or_node_order_dependence(
        self,
    ):
        ctx = make_context(
            {"A": (0, 0, 0), "B": (1, 0, 0)},
            [
                dict(
                    name="P1",
                    start="A",
                    end="B",
                    length=1,
                    diameter=0.02,
                    initial=70,
                    wall=0,
                ),
                dict(
                    name="P2",
                    start="B",
                    end="A",
                    length=1,
                    diameter=0.02,
                    initial=20,
                    wall=0,
                ),
            ],
            options=NO_HEAT,
        )
        volume = ctx.wn.get_link("P1").volume
        summary = advance_thermal_interval(ctx, {"P1": volume, "P2": volume}, {}, 1)
        self.assertAlmostEqual(ctx.wn.get_link("P1").temperature, 20)
        self.assertAlmostEqual(ctx.wn.get_link("P2").temperature, 70)
        self.assertEqual(summary.transport_steps, 1)
        self.assertEqual(summary.source_transport_energy_J, 0)
        for _, pipe in ctx.wn.pipes():
            self.assertAlmostEqual(sum(p["volume"] for p in pipe.packages), volume)

    def test_junction_mixing_aligns_front_times_instead_of_averaging_whole_interval(
        self,
    ):
        ctx = pair_context(options=NO_HEAT)
        streams = [_Stream(1, [(1, 70), (1, 20)]), _Stream(1, [(2, 10)])]
        self.assertEqual(_mix(ctx, streams, 2), [(1, 40), (1, 15)])
        self.assertEqual(_mix(ctx, list(reversed(streams)), 2), [(1, 40), (1, 15)])

    def test_zero_flow_merges_before_heat_prediction_and_does_not_merge_other_links(
        self,
    ):
        ctx = pair_context()
        for _, pipe in ctx.wn.pipes():
            pipe.packages = [
                make_package(pipe.volume / 3, t, pipe.name) for t in (20, 70, 20)
            ]
        prepare_packages(ctx, {"P1": 0, "P2": 0.0001})
        self.assertEqual(len(ctx.wn.get_link("P1").packages), 1)
        self.assertEqual(len(ctx.wn.get_link("P2").packages), 3)

    def test_reversed_flow_orients_packages_and_preserves_endpoint_temperatures(self):
        ctx = pair_context(options=NO_HEAT)
        pipe = ctx.wn.get_link("P1")
        pipe.packages = [make_package(pipe.volume / 2, t, pipe.name) for t in (20, 70)]
        prepare_packages(ctx, {"P1": -0.0001, "P2": 0})
        self.assertEqual(pipe.start_node_packages, "B")
        self.assertEqual([p["temperature"] for p in pipe.packages], [70, 20])

    def test_flowing_stagnant_ri_is_diagnostic_only_and_strong_flow_is_not_flagged(
        self,
    ):
        options = ThermalOptions(radial=False, axial_conduction=False)
        ctx = pair_context(options=options)
        weak = {"P1": 1e-8, "P2": 0}
        records = suppressed_convection_diagnostics(ctx, weak)
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["flagged"])
        self.assertEqual(records[0]["flow_state"], "flowing_stagnant")
        summary = advance_heat_exchange(ctx, weak, 10)
        self.assertEqual(ctx.wn.get_link("P1").temperature, 70)
        self.assertEqual(ctx.wn.get_link("P2").temperature, 20)
        self.assertEqual(sum(summary.net_heat_J.values()), 0)
        strong = suppressed_convection_diagnostics(ctx, {"P1": 0.001, "P2": 0})
        self.assertFalse(strong[0]["flagged"])
        self.assertEqual(suppressed_convection_diagnostics(ctx, {}), [])
        advance_heat_exchange(ctx, {}, 10)
        self.assertLess(ctx.wn.get_link("P1").temperature, 70)

    def test_richardson_threshold_applies_to_flowing_axial_exchange(self):
        # With equal internal diameters and constant water properties, Ri = g β ΔT D / v².
        # Hold the water in place during this heat step to isolate buoyancy.
        for separate in (False, True):
            opt = ThermalOptions(
                radial=False, axial_conduction=False, integration_method="implicit",
                separate_pipe_wall=separate, axial_convection_mode="richardson",
                richardson_threshold=0.1,
            )
            for ri in (0.099, 0.101):
                for sign in (-1, 1):
                    with self.subTest(separate=separate, ri=ri, sign=sign):
                        ctx = pair_context(options=opt)
                        d = ctx.wn.get_link("P1").diameter
                        v = np.sqrt(ctx.gravity * 0.0002 * 50 * d / ri)
                        q = sign * v * np.pi * d**2 / 4
                        flows = dict(P1=q, P2=q)
                        row, = suppressed_convection_diagnostics(ctx, flows)
                        self.assertAlmostEqual(row["richardson"], ri, places=12)
                        self.assertEqual(row["exchange_enabled"], ri > 0.1)
                        step = advance_heat_exchange(ctx, flows, 0.01)
                        self.assertEqual(step.net_heat_J["P2"] > 0, ri > 0.1)
                        self.assertAlmostEqual(sum(step.net_heat_J.values()), 0, places=9)

    def test_vertical_stratification_controls_axial_exchange_at_rest_and_low_flow(self):
        opt = ThermalOptions(
            radial=False, axial_conduction=False, integration_method="implicit",
            separate_pipe_wall=True, axial_convection_mode="richardson",
        )
        nodes = {"A": (0, 0, 0), "B": (0, 0, 0.1), "C": (0, 0, 0.2)}
        for lower, upper in ((20, 70), (70, 20)):
            for q in (0.0, 1e-7, -1e-7):
                with self.subTest(lower=lower, upper=upper, flow=q):
                    ctx = make_context(nodes, [
                        dict(name="P1", start="A", end="B", length=0.1, diameter=0.01,
                             initial=lower),
                        dict(name="P2", start="B", end="C", length=0.1, diameter=0.01,
                             initial=upper),
                    ], options=opt)
                    step = advance_heat_exchange(ctx, dict(P1=q, P2=q), 0.01)
                    if lower > upper:
                        self.assertGreater(step.net_heat_J["P2"], 0)
                    else:
                        self.assertAlmostEqual(step.net_heat_J["P2"], 0, places=10)
                    self.assertAlmostEqual(sum(step.net_heat_J.values()), 0, places=9)

    def test_conduction_remains_active_with_flow_when_natural_convection_is_suppressed(
        self,
    ):
        ctx = pair_context(options=ThermalOptions(radial=False))
        advance_heat_exchange(ctx, {"P1": 0.0001, "P2": 0.0001}, 1)
        self.assertLess(ctx.wn.get_link("P1").temperature, 70)
        self.assertGreater(ctx.wn.get_link("P2").temperature, 20)

    def test_implicit_conduction_handles_thin_flowing_packages_without_overshoot(self):
        ctx = pair_context(
            options=ThermalOptions(
                radial=False, axial_convection=False, integration_method="implicit"
            )
        )
        pipe = ctx.wn.get_link("P1")
        v = pipe.volume
        pipe.packages = [
            make_package(v * fraction, t, pipe.name)
            for fraction, t in ((1e-9, 20), (1e-9, 70), (1 - 2e-9, 20))
        ]
        from tests.support.thermal_stability import constant_capacity

        def energy():
            return sum(
                constant_capacity(p)
                * sum(q["volume"] * q["temperature"] for q in p.packages)
                / p.volume
                for _, p in ctx.wn.pipes()
            )

        before = energy()
        summary = advance_heat_exchange(ctx, {"P1": 0.0001, "P2": 0.0001}, 1)
        self.assertLess(summary.accepted_substeps, 100)
        self.assertLess(abs(energy() - before) / before, 1e-8)
        for _, link in ctx.wn.pipes():
            self.assertTrue(all(20 <= p["temperature"] <= 70 for p in link.packages))

    def test_implicit_pair_conduction_matches_analytic_cooling_with_time_refinement(
        self,
    ):
        errors = []
        for tolerance in (0.1, 0.025):
            ctx = pair_context(
                options=ThermalOptions(
                    radial=False,
                    axial_convection=False,
                    integration_method="implicit",
                    max_temperature_change_K=tolerance,
                )
            )
            from thapps.temperature import _snapshot

            cells, *_ = _snapshot(ctx, {}, ctx.thermal_options)
            g = 1 / (1 / cells[0].half_conductance + 1 / cells[1].half_conductance)
            expected = 45 + 25 * np.exp(-2 * g * 1000 / cells[0].capacity)
            summary = advance_heat_exchange(ctx, {}, 1000)
            errors.append(abs(ctx.wn.get_link("P1").temperature - expected))
            self.assertLess(summary.maximum_balance_residual_J, 1e-9)
        self.assertLess(errors[1], errors[0])
        self.assertLess(errors[1], 0.02)
