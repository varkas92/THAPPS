"""Local-only checks for full-interval displacement and interior physics switches."""

import unittest
from dataclasses import replace
from unittest.mock import patch

import numpy as np

from tests.support.thermal_stability import make_context, pair_context
from thapps.temperature import (
    ThermalOptions,
    TransportOptions,
    advance_heat_exchange,
    advance_thermal_interval,
    make_package,
)

NO_HEAT = ThermalOptions(
    radial=False,
    axial_conduction=False,
    axial_convection=False,
    merge_temperature_tolerance_C=None,
)


def line_context(count=5, *, heater=False):
    nodes = {"R": (-1, 0, 0), **{f"N{i}": (i * 0.1, 0, 0) for i in range(count + 1)}}
    pipes = [
        dict(
            name="SOURCE",
            start="R",
            end="N0",
            length=0.001,
            diameter=1,
            initial=70,
            source=70,
            kind="boundary",
        )
    ]
    pipes += [
        dict(
            name=f"P{i}",
            start=f"N{i-1}",
            end=f"N{i}",
            length=0.1,
            diameter=0.02,
            initial=20,
            wall=0,
        )
        for i in range(1, count + 1)
    ]
    if heater:
        pipes[1].update(kind="heater", target=70, initial=70)
        pipes[0].update(initial=6, source=6)
    ctx = make_context(nodes, pipes, options=NO_HEAT)
    flow = ctx.wn.get_link("P1").volume  # One physical-pipe volume per second.
    # These are prescribed thermal tests, not hydraulic solves. The excluded
    # virtual connector carries zero resolved flow; N0 is the explicit source.
    return (
        ctx,
        {
            name: 0.0 if pipe.thermal_kind == "boundary" else flow
            for name, pipe in ctx.wn.pipes()
        },
        {f"N{count}": flow},
    )


class SequentialTransportChecks(unittest.TestCase):
    def assert_volumes(self, ctx):
        for _, pipe in ctx.wn.pipes():
            if pipe.thermal_kind in {"pipe", "heater"}:
                self.assertAlmostEqual(
                    sum(p["volume"] for p in pipe.packages), pipe.volume, places=14
                )

    def test_one_interval_crosses_many_links_and_splits_the_final_front(self):
        ctx, flows, demands = line_context()
        summary = advance_thermal_interval(ctx, flows, demands, 3.5)
        self.assertEqual(summary.transport_steps, 1)
        self.assertEqual(summary.heat_substeps, 1)
        self.assertGreater(summary.transport_events, 0)
        np.testing.assert_allclose(
            [ctx.wn.get_link(f"P{i}").temperature for i in (1, 2, 3)], [70, 70, 70]
        )
        self.assertAlmostEqual(ctx.wn.get_link("P4").temperature, 45)
        self.assertEqual(ctx.wn.get_link("P5").temperature, 20)
        self.assertEqual(
            [p["temperature"] for p in ctx.wn.get_link("P4").packages], [70, 20]
        )
        self.assert_volumes(ctx)

    def test_long_interval_flushes_the_whole_line_without_residence_substeps(self):
        ctx, flows, demands = line_context()
        summary = advance_thermal_interval(ctx, flows, demands, 10)
        self.assertEqual(summary.transport_steps, 1)
        self.assertEqual(summary.heat_substeps, 1)
        np.testing.assert_allclose(
            [ctx.wn.get_link(f"P{i}").temperature for i in range(1, 6)], [70] * 5
        )
        self.assert_volumes(ctx)

    def test_heat_is_called_once_only_after_all_packages_have_arrived(self):
        ctx, flows, demands = line_context()
        observed = []

        def heat(context, flow, duration, *, link_status=None):
            observed.append((duration, context.wn.get_link("P4").temperature))
            return advance_heat_exchange(context, flow, duration, link_status=link_status)

        with patch("thapps.temperature.advance_heat_exchange", side_effect=heat):
            advance_thermal_interval(ctx, flows, demands, 3.5)
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0][0], 3.5)
        self.assertAlmostEqual(observed[0][1], 45)

    def test_source_and_demand_energy_close_a_constant_property_open_line(self):
        ctx, flows, demands = line_context()
        before = sum(p.volume * p.temperature for _, p in ctx.wn.pipes() if p.volume)
        summary = advance_thermal_interval(ctx, flows, demands, 7.25)
        after = sum(
            sum(q["volume"] * q["temperature"] for q in p.packages)
            for _, p in ctx.wn.pipes()
            if p.volume
        )
        self.assertAlmostEqual(
            (summary.source_transport_energy_J - summary.demand_transport_energy_J)
            / (1000 * 4180),
            after - before,
            places=12,
        )

    def test_closed_loop_can_rotate_multiple_times_and_preserve_water_energy(self):
        def context():
            return make_context(
                {"A": (0, 0, 0), "B": (0.1, 0, 0)},
                [
                    dict(
                        name="P1",
                        start="A",
                        end="B",
                        length=0.1,
                        diameter=0.02,
                        initial=70,
                        wall=0,
                    ),
                    dict(
                        name="P2",
                        start="B",
                        end="A",
                        length=0.1,
                        diameter=0.02,
                        initial=20,
                        wall=0,
                    ),
                ],
                options=NO_HEAT,
            )

        ctx, reference = context(), context()
        flow = ctx.wn.get_link("P1").volume
        flows = {"P1": flow, "P2": flow}
        summary = advance_thermal_interval(ctx, flows, {}, 5.25)
        old = advance_thermal_interval(
            reference,
            flows,
            {},
            5.25,
            options=TransportOptions(advection_method="residence_reference"),
        )
        self.assertEqual(summary.transport_steps, 1)
        self.assertGreater(old.transport_steps, 1)
        self.assertAlmostEqual(ctx.wn.get_link("P1").temperature, 32.5)
        self.assertAlmostEqual(ctx.wn.get_link("P2").temperature, 57.5)
        for name in flows:
            self.assertAlmostEqual(
                ctx.wn.get_link(name).temperature,
                reference.wn.get_link(name).temperature,
            )
        self.assertEqual(summary.source_transport_energy_J, 0)
        self.assertEqual(summary.demand_transport_energy_J, 0)
        self.assert_volumes(ctx)

    def test_reversed_chain_transports_in_the_hydraulic_direction(self):
        ctx = make_context(
            {"R": (2, 0, 0), "A": (0, 0, 0), "B": (0.1, 0, 0)},
            [
                dict(
                    name="SOURCE",
                    start="R",
                    end="B",
                    length=0.001,
                    diameter=1,
                    initial=70,
                    source=70,
                    kind="boundary",
                ),
                dict(
                    name="P",
                    start="A",
                    end="B",
                    length=0.1,
                    diameter=0.02,
                    initial=20,
                    wall=0,
                ),
            ],
            options=NO_HEAT,
        )
        pipe = ctx.wn.get_link("P")
        q = pipe.volume
        advance_thermal_interval(ctx, {"SOURCE": 0, "P": -q}, {"A": q}, 0.5)
        self.assertEqual(pipe.start_node_packages, "B")
        self.assertAlmostEqual(pipe.temperature, 45)
        self.assertEqual([p["temperature"] for p in pipe.packages], [70, 20])
        self.assert_volumes(ctx)

    def test_equal_time_inlet_fronts_mix_without_spurious_intermediate_parcels(self):
        nodes = {
            "RH": (-2, 0, 0),
            "RC": (-2, 1, 0),
            "H": (-1, 0, 0),
            "C": (-1, 1, 0),
            "J": (0, 0, 0),
            "D": (1, 0, 0),
        }
        pipes = [
            dict(
                name="SH",
                start="RH",
                end="H",
                length=0.001,
                diameter=1,
                initial=70,
                source=70,
                kind="boundary",
            ),
            dict(
                name="SC",
                start="RC",
                end="C",
                length=0.001,
                diameter=1,
                initial=10,
                source=10,
                kind="boundary",
            ),
            dict(
                name="HOT",
                start="H",
                end="J",
                length=0.1,
                diameter=0.02,
                initial=20,
                wall=0,
            ),
            dict(
                name="COLD",
                start="C",
                end="J",
                length=0.1,
                diameter=0.02,
                initial=20,
                wall=0,
            ),
            dict(
                name="MIX",
                start="J",
                end="D",
                length=0.2,
                diameter=0.02,
                initial=20,
                wall=0,
            ),
        ]
        first, second = make_context(nodes, pipes, options=NO_HEAT), make_context(
            nodes, list(reversed(pipes)), options=NO_HEAT
        )
        q = first.wn.get_link("HOT").volume
        flows = {"SH": 0, "SC": 0, "HOT": q, "COLD": q, "MIX": 2 * q}
        for ctx in (first, second):
            advance_thermal_interval(ctx, flows, {"D": 2 * q}, 1.5)
            np.testing.assert_allclose(
                sorted(p["temperature"] for p in ctx.wn.get_link("MIX").packages),
                [20, 40],
            )
            self.assertAlmostEqual(ctx.wn.get_link("MIX").temperature, 30)
            self.assert_volumes(ctx)

    def test_time_aligned_junction_mixing_keeps_fronts_instead_of_interval_means(self):
        nodes = {
            "RH": (-2, 0, 0),
            "RC": (-2, 1, 0),
            "H": (-1, 0, 0),
            "C": (-1, 1, 0),
            "J": (0, 0, 0),
            "D": (1, 0, 0),
        }
        pipes = [
            dict(
                name="SH",
                start="RH",
                end="H",
                length=0.001,
                diameter=1,
                initial=70,
                source=70,
                kind="boundary",
            ),
            dict(
                name="SC",
                start="RC",
                end="C",
                length=0.001,
                diameter=1,
                initial=10,
                source=10,
                kind="boundary",
            ),
            dict(
                name="HOT",
                start="H",
                end="J",
                length=0.1,
                diameter=0.02,
                initial=20,
                wall=0,
            ),
            dict(
                name="COLD",
                start="C",
                end="J",
                length=0.2,
                diameter=0.02,
                initial=20,
                wall=0,
            ),
            dict(
                name="MIX",
                start="J",
                end="D",
                length=0.2,
                diameter=0.02,
                initial=20,
                wall=0,
            ),
        ]
        ctx = make_context(nodes, pipes, options=NO_HEAT)
        q = ctx.wn.get_link("HOT").volume
        summary = advance_thermal_interval(
            ctx,
            {"SH": 0, "SC": 0, "HOT": q, "COLD": q, "MIX": 2 * q},
            {"D": 2 * q},
            2.5,
        )
        mixed = ctx.wn.get_link("MIX")
        np.testing.assert_allclose([p["temperature"] for p in mixed.packages], [40, 45])
        np.testing.assert_allclose(
            [p["volume"] / mixed.volume for p in mixed.packages], [0.5, 0.5]
        )
        self.assertAlmostEqual(mixed.temperature, 42.5)
        self.assertEqual(summary.transport_steps, 1)
        self.assert_volumes(ctx)

    def test_ideal_heater_accounts_for_more_than_one_storage_volume(self):
        ctx, flows, demands = line_context(2, heater=True)
        summary = advance_thermal_interval(ctx, flows, demands, 3)
        self.assertEqual(ctx.wn.get_link("P1").temperature, 70)
        self.assertEqual(ctx.wn.get_link("P2").temperature, 70)
        expected = flows["P1"] * 3 * 1000 * 4180 * (70 - 6)
        self.assertAlmostEqual(summary.heater_heat_J["P1"] / expected, 1)
        self.assert_volumes(ctx)

    def test_invalid_options_and_event_limit_fail_explicitly(self):
        for kwargs in ({"advection_method": "unknown"}, {"max_transport_events": 0}):
            with self.assertRaises(ValueError):
                TransportOptions(**kwargs)
        ctx, flows, demands = line_context()
        with self.assertRaisesRegex(RuntimeError, "front-event limit"):
            advance_thermal_interval(
                ctx,
                flows,
                demands,
                10,
                options=TransportOptions(max_transport_events=1),
            )


class RetainedWaterChecks(unittest.TestCase):
    """Resolve front arrivals without losing real remainders or retaining artificial ones."""

    @staticmethod
    def tracked_line(count):
        from thapps.indicators import IndicatorTracker

        ctx, flows, demands = line_context(count)
        ctx.indicators = IndicatorTracker(ctx, dict(
            wall_cardinal_C=[15., 38., 45.], bulk_cardinal_C=[15., 38., 45.],
            inactivation=dict(temperature_C=[80., 90.], log10_per_s=[1., 2.]),
            domains={n: "hot_water_distribution" for n, q in flows.items() if q},
        ))
        return ctx, flows, demands

    def test_exact_flush_across_several_transit_times(self):
        from thapps.indicators import HISTORY, ZERO

        for count, dt in ((3, 1.), (7, .2), (58, .2), (100, 1.)):
            with self.subTest(count=count, dt=dt):
                ctx, flows, demands = self.tracked_line(count)
                q = count * flows["P1"] / dt
                flows = {n: q if f else 0. for n, f in flows.items()}
                advance_thermal_interval(ctx, flows, dict.fromkeys(demands, q), dt)
                for i in range(1, count + 1):
                    pipe = ctx.wn.get_link(f"P{i}")
                    self.assertEqual(len(pipe.packages), 1)
                    parcel = pipe.packages[0]
                    self.assertEqual(parcel[HISTORY], ZERO)
                    self.assertAlmostEqual(parcel["temperature"], 70.)
                    self.assertAlmostEqual(parcel["water_age_s"], dt * (i - .5) / count)

    def test_roundoff_and_genuine_remainders(self):
        from math import ulp
        from thapps.indicators import HISTORY, ZERO

        for relative in (None, .0001):
            ctx, flows, demands = self.tracked_line(1)
            pipe = ctx.wn.get_link("P1")
            v = pipe.volume
            left = ulp(v) if relative is None else relative * v
            flows["P1"] = demands["N1"] = v - left
            advance_thermal_interval(ctx, flows, demands, 1.)
            self.assertEqual(pipe.packages[0][HISTORY], ZERO)
            if relative is None:
                self.assertEqual(len(pipe.packages), 1)
            else:
                self.assertEqual(len(pipe.packages), 2)
                self.assertAlmostEqual(pipe.packages[1]["volume"] / v, relative)
                self.assertGreater(pipe.packages[1][HISTORY][0][0], 0.)
                self.assertAlmostEqual(pipe.packages[1]["water_age_s"], 1.)

    def test_zero_time_keeps_water_order_and_stagnant_fronts(self):
        for method in ("sequential", "residence_reference"):
            ctx, flows, _ = line_context(1)
            pipe = ctx.wn.get_link("P1")
            pipe.packages = [make_package(pipe.volume / 2, t, pipe.name) for t in (20., 70.)]
            start = pipe.start_node_packages
            original = [p.copy() for p in pipe.packages]
            for q in (0., -pipe.volume):
                flows["P1"] = q
                step = advance_thermal_interval(
                    ctx, flows, {}, 0., options=TransportOptions(advection_method=method)
                )
                self.assertEqual(step.transport_steps, 0)
                self.assertEqual(step.heat_substeps, 0)
                self.assertEqual(pipe.packages, original)
                self.assertEqual(pipe.start_node_packages, start)
                self.assertIsNone(getattr(ctx, "transport_check_valve_guard", None))


class InteriorExchangeChecks(unittest.TestCase):
    def single(self, **options):
        ctx = make_context(
            {"A": (0, 0, 0), "B": (0.1, 0, 0)},
            [
                dict(
                    name="P",
                    start="A",
                    end="B",
                    length=0.1,
                    diameter=0.02,
                    initial=20,
                    wall=0,
                )
            ],
            options=ThermalOptions(
                radial=False, integration_method="implicit", **options
            ),
        )
        pipe = ctx.wn.get_link("P")
        pipe.packages = [make_package(pipe.volume / 2, t, pipe.name) for t in (70, 20)]
        return ctx

    def test_internal_convection_switch_is_redundant_at_resolved_flow(self):
        values = []
        for enabled in (True, False):
            ctx = self.single(axial_conduction=False, internal_axial_convection=enabled)
            advance_heat_exchange(ctx, {"P": 1e-6}, 10)
            values.append([p["temperature"] for p in ctx.wn.get_link("P").packages])
        self.assertEqual(values, [[70, 20], [70, 20]])

    def test_internal_conduction_can_be_disabled_without_averaging_the_packages(self):
        active = self.single(axial_convection=False)
        disabled = self.single(axial_convection=False, internal_axial_conduction=False)
        advance_heat_exchange(active, {"P": 1e-6}, 1)
        advance_heat_exchange(disabled, {"P": 1e-6}, 1)
        self.assertLess(active.wn.get_link("P").packages[0]["temperature"], 70)
        self.assertEqual(
            [p["temperature"] for p in disabled.wn.get_link("P").packages], [70, 20]
        )

    def test_inter_link_conduction_and_stagnant_convection_remain_enabled(self):
        for conduction in (True, False):
            options = ThermalOptions(
                radial=False,
                axial_conduction=conduction,
                axial_convection=not conduction,
                internal_axial_conduction=False,
                internal_axial_convection=False,
                integration_method="implicit",
            )
            ctx = pair_context(options=options)
            advance_heat_exchange(
                ctx, {"P1": 1e-6, "P2": 1e-6} if conduction else {}, 1
            )
            self.assertLess(ctx.wn.get_link("P1").temperature, 70)
            self.assertGreater(ctx.wn.get_link("P2").temperature, 20)

    def test_radial_exchange_still_evolves_each_package(self):
        ctx = self.single(
            internal_axial_conduction=False, internal_axial_convection=False
        )
        ctx.thermal_options = replace(ctx.thermal_options, radial=True)
        advance_heat_exchange(ctx, {"P": 1e-6}, 1)
        first, last = ctx.wn.get_link("P").packages
        self.assertLess(first["temperature"], 70)
        self.assertGreater(first["temperature"], 21)
        self.assertGreater(last["temperature"], 20)
        self.assertLess(last["temperature"], 21)


if __name__ == "__main__":
    unittest.main()
