"""Reference values for radial heat transfer, independent of example networks."""

import math
import unittest
from types import SimpleNamespace

import numpy as np

from tests.support.two_pipe_fixture import material_properties
from thapps.properties import (
    _inclined_air_nusselt,
    get_Nusselt_forced,
    get_Nusselt_natural,
    get_R,
    radial_resistances,
)


def pipe_parcel(angle, temperature=60, insulation=0.020, wall=False):
    """Use a 1.04 m parcel, a 20 mm internal diameter and a 26 °C room."""
    link = SimpleNamespace(
        length=1.04, diameter=0.020, theta=math.radians(angle), temperature_infinity=26,
        mat_pipe="cu", e_link=0.001, insulator=insulation > 0,
        e_insulator=insulation, k_insulator=0.037,
        wall=wall, k_wall=1.5, z_wall=0.1,
    )
    parcel = dict(
        volume=1.04 * math.pi * link.diameter**2 / 4,
        temperature=temperature, temperature_s_in=temperature,
        temperature_s_ex_air=temperature,
    )
    return link, parcel


class RadialHeatTransfer(unittest.TestCase):
    def test_air_reference_values_include_curvature(self):
        # Independent evaluations of Eqs. (23) and (21) in Vargas et al.
        # (2025), with Pr = 0.7 and L/D = 25. Fixing numbers here also
        # catches mistakes shared by the scalar and array implementations.
        rayleigh = np.array([1e3, 1e6, 1e8, 1e9, 1e10])
        expected = [21.1737440146, 34.3755253803, 84.0541753425,
                    150.1593566609, 285.2849232708]
        result = _inclined_air_nusselt(rayleigh / 0.7, 0.7, 1.0, 0.04)
        np.testing.assert_allclose(result, expected, rtol=1e-10)

    def test_air_is_continuous_at_former_transition(self):
        for prandtl in (0.68, 0.70, 0.72):
            with self.subTest(prandtl=prandtl):
                values = [
                    _inclined_air_nusselt(ra / prandtl, prandtl, 1.0, 0.04)
                    for ra in (1e9 - 1, 1e9, 1e9 + 1)
                ]
                np.testing.assert_allclose(values, values[1], rtol=1e-9)

    def test_heat_rate_through_the_pipe_and_insulation(self):
        # Reference heat rates [W] from solving the two surface balances
        # simultaneously with the same constants and both water-film terms.
        cases = [
            (29.999, 60, 0.020, 6.04979),
            (30, 60, 0.020, 5.63792),
            (90, 60, 0.020, 5.88361),
            (90, 60, 0.000, 14.05587),
            (45, 8, 0.000, -5.92304),
        ]
        props = material_properties()
        pairs = [pipe_parcel(angle, t, ins) for angle, t, ins, _ in cases]
        links, parcels = zip(*pairs)
        batch = radial_resistances(links, parcels, [0.0] * len(pairs), props, 9.81)
        for (link, parcel), result, (_, t, ins, expected) in zip(pairs, batch, cases):
            with self.subTest(angle=link.theta, temperature=t, insulation=ins):
                single = get_R(link, parcel, 0.0, props, 9.81)
                self.assertAlmostEqual((t - 26) / single[0], expected, delta=0.01)
                self.assertAlmostEqual((t - 26) / result[0], expected, delta=0.01)
                np.testing.assert_allclose(result, single, rtol=1e-11, atol=1e-12)

    def test_equilibrium_and_embedded_pipes(self):
        props = material_properties()
        pairs = [pipe_parcel(90, 26), pipe_parcel(45, wall=True)]
        links, parcels = zip(*pairs)
        with np.errstate(all="raise"):
            batch = radial_resistances(links, parcels, [0.0, 0.0], props, 9.81)
            singles = [get_R(link, parcel, 0.0, props, 9.81) for link, parcel in pairs]
        np.testing.assert_allclose(batch, singles)
        self.assertTrue(np.isfinite(batch).all())
        self.assertGreater(batch[0][-1], 0)
        self.assertEqual(batch[0][-2], 0)
        self.assertGreater(batch[1][-2], 0)
        self.assertEqual(batch[1][-1], 0)

    def test_water_film_adds_coefficients_with_their_own_lengths(self):
        # Zero expansion fixes the natural term at Nu = 5.9. The forced
        # term uses the internal diameter even at its zero-flow limit of 3.66.
        props = material_properties()
        props["w_beta"] = lambda temperature: 0.0
        for re in (0.0, 1.0, 1500.0, 20000.0):
            for length in (0.01, 0.10, 1.04):
                pairs = [pipe_parcel(angle) for angle in (0, 29.99, 30, 45, 90)]
                links, parcels = zip(*pairs)
                diameter = links[0].diameter
                area = math.pi * diameter**2 / 4
                for parcel in parcels:
                    parcel["volume"] = area * length
                flow = area * re * 1e-6 / diameter
                pr = 4180 * 0.001 / 0.6
                x = re * pr * diameter / links[0].length
                nu = (3.66 + 0.065 * x / (1 + 0.04 * x ** (2 / 3))
                      if re < 1e4 else 0.023 * re**0.8 * pr ** (1 / 3))
                batch = radial_resistances(links, parcels, [flow] * len(pairs), props, 9.81)
                for (link, parcel), result in zip(pairs, batch):
                    with self.subTest(re=re, length=length, radians=link.theta):
                        natural_length = diameter if link.theta < math.pi / 6 else link.length
                        h = 0.6 * (nu / diameter + 5.9 / natural_length)
                        expected = 1 / (math.pi * diameter * length * h)
                        single = get_R(link, parcel, flow, props, 9.81)
                        self.assertAlmostEqual(single[1], expected, places=10)
                        self.assertAlmostEqual(result[1], expected, places=10)

    def test_warm_parcels_against_a_cold_stationary_wall(self):
        # For the water-side film and inner half of the wall, solve for
        # the surface temperature independently of the THAPPS iteration.
        from scipy.optimize import brentq

        props = material_properties()
        props["pex_k"] = lambda temperature: 0.4
        link, parcel = pipe_parcel(0, temperature=38, insulation=0)
        link.mat_pipe, link.e_link, link.length = "pex", 0.0025, 1.1
        link.temperature_s_ex_air = link.temperature_infinity = 21.0
        d = link.diameter = 0.010
        length = 0.040
        area = math.pi * d**2 / 4
        parcel["volume"] = area * length
        half_wall = math.log(1.5) / (4 * math.pi * length * 0.4)
        pr = 4180 * 0.001 / 0.6
        velocities = [0.0, 0.001, 0.01, 0.04, 0.1]
        n = len(velocities)
        batch = radial_resistances(
            [link] * n, [parcel] * n, [v * area for v in velocities],
            props, 9.81, pipe_wall_C=[21.0] * n,
        )
        for velocity, result in zip(velocities, batch):
            with self.subTest(velocity=velocity):
                x = velocity * d / 1e-6 * pr * d / link.length
                forced = 3.66 + 0.065 * x / (1 + 0.04 * x ** (2 / 3))

                def residual(surface):
                    ra = 9.81 * 0.0002 * (38 - surface) * d**3 * pr / 1e-12
                    natural = 0.59 * max(ra, 1e4)**0.25
                    q = math.pi * length * 0.6 * (forced + natural) * (38 - surface)
                    return q - (surface - 21) / half_wall

                surface = brentq(residual, 21.0, 38.0)
                expected = (surface - 21) / half_wall
                actual = 17 / (result[1] + result[2] / 2)
                self.assertAlmostEqual(actual, expected, delta=0.01)

    def test_stationary_wall_rates_follow_parcel_contact_area(self):
        # A 100 mm PEX section with 20 mm insulation. Only the parcel
        # partition changes. Compare the two heat rates separately.
        props = material_properties()
        props["pex_k"] = lambda t: .4
        for angle in (0., 90.):
            pipe, water = pipe_parcel(angle)
            pipe.diameter, pipe.length, pipe.e_link = .010, .1, .002
            pipe.mat_pipe, pipe.k_insulator = "pex", .036
            pipe.temperature_infinity, pipe.temperature_s_ex_air = 21., 60.
            volume = math.pi * pipe.diameter**2 / 4 * pipe.length
            shares = np.array([1., .5, .2, .01, .0001])
            for bulk, wall in ((60., 60.), (60., 21.), (21., 60.)):
                with self.subTest(angle=angle, bulk=bulk, wall=wall):
                    parcels = [dict(water, temperature=bulk, volume=volume*s) for s in shares]
                    r = np.array(radial_resistances(
                        [pipe] * len(parcels), parcels, np.zeros(len(parcels)), props,
                        9.81, pipe_wall_C=np.full(len(parcels), wall),
                    ))
                    inside = (bulk - wall) / (r[:, 1] + r[:, 2] / 2)
                    outside = (wall - 21.) / (r[:, 2] / 2 + r[:, 3:].sum(axis=1))
                    np.testing.assert_allclose(inside, inside[0] * shares, rtol=1e-11)
                    np.testing.assert_allclose(outside, outside[0] * shares, rtol=1e-11)
                    if angle == 0. and wall == 60.:
                        # Independent solution of the outer surface balance.
                        self.assertAlmostEqual(outside[0], .51799645, delta=.001)

    def test_one_outside_film_for_water_at_different_temperatures(self):
        pipe, water = pipe_parcel(0)
        pipe.temperature_s_ex_air = 60.
        pipe.mat_pipe, pipe.e_link = "pex", .002
        props = material_properties()
        props["pex_k"] = lambda t: .4
        parcels = [dict(water, temperature=t, volume=water["volume"]*s)
                   for t, s in ((60., .95), (21., .05))]
        r = np.array(radial_resistances(
            [pipe, pipe], parcels, [0., 0.], props, 9.81, pipe_wall_C=[60., 60.],
        ))
        room = pipe.temperature_infinity
        q = (60. - room) / (r[:, 2] / 2 + r[:, 3:].sum(axis=1))
        outer = room + r[:, 5] * q
        self.assertAlmostEqual(outer[0], outer[1], places=11)

    def test_bulk_reynolds_number_and_film_properties(self):
        # With a warm wall, using the film viscosity for Re can switch
        # the forced correlation repeatedly at a constant flow rate.
        from scipy.optimize import brentq

        props = material_properties()
        props["pex_k"] = lambda t: 0.4
        props["w_mu"] = lambda t: 0.001 * np.exp(-0.024 * (t - 20))
        props["w_rho"] = lambda t: 998 - 0.3 * (t - 20)
        props["w_k"] = lambda t: 0.6 + 0.0015 * (t - 20)

        link, parcel = pipe_parcel(0, temperature=20, insulation=0, wall=True)
        link.mat_pipe, link.e_link, link.length = "pex", 0.0025, 1.0
        link.temperature_s_ex_air = link.temperature_infinity = 38.0
        d = link.diameter = 0.010
        area = math.pi * d**2 / 4
        parcel["volume"] = area * link.length
        r_pipe = math.log(1.5) / (2 * math.pi * 0.4)
        r_solid = math.log(8 * link.z_wall / (math.pi * 0.015)) / (2 * math.pi * link.k_wall)

        # Solve the surface balance independently for a 1 m parcel.
        # Use the same flow in the series and stationary-wall paths.
        speeds = [0.98, 1.00, 1.02]
        n = len(speeds)
        flows = [speed * area for speed in speeds]
        args = [link] * n, [parcel] * n, flows, props, 9.81
        series = radial_resistances(*args)
        split = radial_resistances(*args, pipe_wall_C=[38.0] * n)
        for i, speed in enumerate(speeds):
            re = speed * d * 998 / 0.001

            def inner_heat(surface):
                film = math.sqrt(20 * surface)
                mu, rho, k = (props[key](film) for key in ("w_mu", "w_rho", "w_k"))
                pr = mu * 4180 / k
                gr = 9.81 * 0.0002 * (surface - 20) * d**3 / (mu / rho)**2
                natural = 0.59 * max(gr * pr, 1e4)**0.25
                x = 2300 * pr * d / link.length
                low = 3.66 + 0.065 * x / (1 + 0.04 * x**(2 / 3))
                high = 0.023 * 10000**0.8 * pr**0.4
                forced = (low + (high - low) * (re - 2300) / 7700
                          if re < 1e4 else 0.023 * re**0.8 * pr**0.4)
                return math.pi * link.length * k * (natural + forced) * (surface - 20)

            scalar = get_R(link, parcel, flows[i], props, 9.81)
            np.testing.assert_allclose(scalar, series[i], rtol=1e-11, atol=1e-12)
            for result, outside in ((series[i], r_pipe + r_solid), (split[i], r_pipe / 2)):
                with self.subTest(re=re, outside=outside):
                    surface = brentq(lambda t: inner_heat(t) - (38 - t) / outside, 20, 38)
                    actual = 18 / (result[1] + outside)
                    self.assertAlmostEqual(actual, inner_heat(surface), delta=0.01)

    def test_forced_interpolation_and_limits(self):
        pr, d, length = 6.8, 0.010, 0.3
        re = np.array([0., 1800., 2300., 4225., 6150., 8075., 10000., 12000.])

        def developing(r):
            x = r * pr * d / length
            return 3.66 + 0.065 * x / (1 + 0.04 * x**(2 / 3))

        for cooling, exponent in ((False, 0.4), (True, 1 / 3)):
            def forced(r):
                return get_Nusselt_forced(r, pr, d, length, cooling)

            high = 0.023 * 10000**0.8 * pr**exponent
            expected = [3.66, developing(1800), *np.linspace(developing(2300), high, 5),
                        0.023 * 12000**0.8 * pr**exponent]
            np.testing.assert_allclose(forced(re), expected, rtol=1e-13)
            np.testing.assert_allclose([forced(float(r)) for r in re], expected, rtol=1e-13)
            for limit in (2300, 10000):
                for side in (math.inf, 0.0):
                    self.assertAlmostEqual(forced(math.nextafter(limit, side)), forced(limit))

    def test_fixed_water_section_across_parcel_and_link_splits(self):
        # Hold the properties and natural Nusselt number fixed to isolate
        # both characteristic lengths from the heat-rate iteration tolerance.
        props = material_properties()
        props["w_beta"] = lambda temperature: 0.
        for angle in (0, 30, 60, 90):
            link, parcel = pipe_parcel(angle, insulation=0)
            link.length = link.pipe_length = 1.
            link.temperature_s_ex_air = 21.
            link.diameter = .01
            area = math.pi * link.diameter**2 / 4
            for re in (0., 2300., 6200., 10000., 15000.):
                flow = area * re * 1e-6 / link.diameter
                rates = []
                for n in (1, 10, 1000):
                    parcel["volume"] = area / n
                    for local_length in (1., 1. / n):
                        link.length = local_length
                        scalar = get_R(link, parcel, flow, props, 9.81)
                        series = radial_resistances([link], [parcel], [flow], props, 9.81)[0]
                        split = radial_resistances(
                            [link], [parcel], [flow], props, 9.81, pipe_wall_C=[21.]
                        )[0]
                        np.testing.assert_allclose(series, scalar, rtol=1e-12)
                        for r in (series, split):
                            rates.append(n / (r[1] + 0.5 * r[2]))
                np.testing.assert_allclose(rates, rates[0], rtol=1e-12)

    def test_water_correlations_keep_their_own_transitions(self):
        self.assertAlmostEqual(get_Nusselt_natural(1e2, 1.0), 5.9)
        self.assertAlmostEqual(get_Nusselt_natural(4.545e9 - 1, 1.0), 153.19178743, places=6)
        self.assertAlmostEqual(get_Nusselt_natural(4.545e9, 1.0), 153.19085841, places=6)
        self.assertAlmostEqual(
            get_Nusselt_forced(1e4, 1.0, 0.02, 1.0, True), 0.023 * 1e4**0.8
        )
