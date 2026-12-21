"""
Evaluate fluid and material properties and radial heat transfer.

The workbook readers in ``thapps.inputs`` prepare the property tables. This
module uses them to calculate the thermal resistances between a water parcel
and its surroundings. With a separate stationary wall, the thermal solver
in ``thapps.temperature`` uses these resistances to update the water and
wall temperatures separately.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from wntr.network.elements import Pipe

# ==========================================================================
# Fluid and pipe properties
# ==========================================================================


def get_property(temperature: float, sheet_name: str, interpolators: dict) -> float:
    """
    Look up a fluid or material property at one temperature.

    Parameters
    ----------
    temperature : float
        Temperature for the property lookup [°C].
    sheet_name : str
        Property sheet in the physical-properties workbook. The prefixes
        ``w_`` and ``a_`` denote water and air. Material prefixes match the
        pipe table, for example ``cu_k`` for copper thermal conductivity.
    interpolators : dict
        Property functions keyed by sheet name.

    Returns
    -------
    float
        Property value in the units of the selected table. The default
        workbook interpolators hold the nearest endpoint outside the table.
    """
    interpolator = interpolators[sheet_name]
    return float(interpolator(temperature))


def get_pipe_properties(pipe_id: str, pipes_df: pd.DataFrame) -> tuple:
    """
    Read the thermal inputs for one pipe or heater.

    Parameters
    ----------
    pipe_id : str
        Pipe link ID in the EPANET network.
    pipes_df : pandas.DataFrame
        Pipe table from ``load_network_properties``, indexed by ``ID``.
        The reader has already converted layer thicknesses to metres.

    Returns
    -------
    tuple
        Ambient and initial bulk temperatures [°C], material key, pipe-wall
        thickness [m], insulation conductivity [W/(m·K)] and thickness [m],
        surrounding material conductivity [W/(m·K)] and depth [m], followed
        by flags for insulation and for a surrounding solid.

    Raises
    ------
    ValueError
        If the ID is missing or ambiguous, the table has no ID index, or
        the link represents a boundary or an excluded element.
    """
    pipe_id = str(pipe_id)
    if pipes_df.index.name != "ID":
        raise ValueError("Use the named SI pipe table returned by load_network_properties.")
    if pipe_id not in pipes_df.index:
        raise ValueError(f"Pipe ID {pipe_id!r} not found in Pipes.")
    row = pipes_df.loc[pipe_id]
    if isinstance(row, pd.DataFrame):
        raise ValueError(f"Duplicate pipe ID {pipe_id!r}.")
    if row.get("element_type", "pipe") in {"boundary", "excluded"}:
        raise ValueError(f"{pipe_id} is not a physical thermal element.")
    return (
        float(row["room_T_C"]),
        float(row["initial_T_C"]),
        row["pipe_material"],
        float(row["e_pipe_m"]),
        float(row["k_insulator_W_mK"]),
        float(row["e_insulator_m"]),
        float(row["k_wall_W_mK"]),
        float(row["z_wall_m"]),
        row["e_insulator_m"] > 0,
        row["z_wall_m"] > 0,
    )


# ==========================================================================
# Water-side convection correlations
# ==========================================================================

# Endpoints for linear interpolation of the forced Nusselt number.
_DEVELOPING_FLOW_MAX_RE = 2_300
_DITTUS_BOELTER_MIN_RE = 10_000


def get_Nusselt_natural(
    Gr: float,
    Pr: float,
) -> float:
    """
    Calculate the water-side Nusselt number for natural convection.

    Parameters
    ----------
    Gr : float
        Grashof number of the water [-].
    Pr : float
        Prandtl number of the water [-].

    Returns
    -------
    float
        Nusselt number [-] for the selected water-side characteristic length.

    Notes
    -----
    The power law uses the Rayleigh number ``Ra = Gr * Pr``. The model holds
    the lower branch at its value for Ra = 10⁴ below that limit. The upper
    branch begins at Ra = 4.545 × 10⁹. The air-side correlations are evaluated
    separately in the radial resistance calculation.
    """
    Ra = Gr * Pr

    if Ra >= 4.545e9:
        C = 0.021
        m = 0.4
    elif Ra >= 1e4:
        C = 0.59
        m = 0.25
    else:
        Ra = 1e4
        C = 0.59
        m = 0.25

    return C * Ra**m


def get_Nusselt_forced(
    Re: float | np.ndarray,
    Pr: float | np.ndarray,
    d: float | np.ndarray,
    L: float | np.ndarray,
    cooling: bool | np.ndarray,
) -> float | np.ndarray:
    """
    Calculate the water-side Nusselt number for forced convection.

    Parameters
    ----------
    Re : float or numpy.ndarray
        Reynolds number based on the internal diameter and bulk-water viscosity [-].
    Pr : float or numpy.ndarray
        Prandtl number evaluated at the water film temperature [-].
    d : float or numpy.ndarray
        Internal pipe diameter [m].
    L : float or numpy.ndarray
        Physical length of the straight pipe section [m].
    cooling : bool or numpy.ndarray
        True when the bulk water is warmer than the stationary wall, or
        warmer than the surroundings for a single series path.

    Returns
    -------
    float or numpy.ndarray
        Nusselt number based on the internal diameter [-].

    Notes
    -----
    The developing-flow expression gives Nu = 3.66 at zero flow.
    Between Re = 2,300 and 10,000, interpolate the Nusselt numbers
    evaluated at the two endpoints with the same film properties.
    The upper endpoint uses the Dittus–Boelter form. This is the
    THAPPS choice of correlations and transition range.
    """
    lower, upper = _DEVELOPING_FLOW_MAX_RE, _DITTUS_BOELTER_MIN_RE
    x = np.minimum(Re, lower) * Pr * d / L
    developing = 3.66 + 0.065 * x / (1 + 0.04 * x ** (2 / 3))
    exponent = np.where(cooling, 1 / 3, 2 / 5)
    turbulent = 0.023 * np.maximum(Re, upper) ** (4 / 5) * Pr**exponent
    fraction = np.clip((Re - lower) / (upper - lower), 0.0, 1.0)
    value = (1 - fraction) * developing + fraction * turbulent
    return float(value) if np.ndim(value) == 0 else value


def _pipe_length(pipe: Pipe) -> float:
    """Use the link length for a single pipe outside a prepared network."""
    return getattr(pipe, "pipe_length", pipe.length)


def _water_film_coefficient(
    nu_natural: float | np.ndarray,
    nu_forced: float | np.ndarray,
    conductivity: float | np.ndarray,
    natural_length: float | np.ndarray,
    diameter: float | np.ndarray,
) -> float | np.ndarray:
    """
    Combine natural and forced convection in the radial water film.

    Parameters
    ----------
    nu_natural, nu_forced : float or numpy.ndarray
        Nusselt numbers evaluated at the same water film temperature [-].
    conductivity : float or numpy.ndarray
        Thermal conductivity of the water [W/(m·K)].
    natural_length : float or numpy.ndarray
        Internal diameter below 30° and straight pipe length otherwise [m].
    diameter : float or numpy.ndarray
        Internal diameter for the forced contribution [m].

    Returns
    -------
    float or numpy.ndarray
        Sum of the two heat transfer coefficients [W/(m²·K)].

    Notes
    -----
    Convert each Nusselt number using its own length before adding the
    coefficients. The model retains both terms at every velocity.
    Extending the forced correlation to zero flow is a modelling
    assumption and introduces no water movement.
    """
    h_natural = nu_natural * conductivity / natural_length
    h_forced = nu_forced * conductivity / diameter
    return h_natural + h_forced


# ==========================================================================
# Air-side natural convection
# ==========================================================================


def _inclined_air_nusselt(
    grashof: float | np.ndarray,
    prandtl: float | np.ndarray,
    length: float | np.ndarray,
    outer_diameter: float | np.ndarray,
) -> float | np.ndarray:
    """
    Calculate the air-side Nusselt number for pipes at least 30° above horizontal.

    Parameters
    ----------
    grashof : float or numpy.ndarray
        Air Grashof number based on the exposed length and g sin(θ) [-].
    prandtl : float or numpy.ndarray
        Air Prandtl number at film temperature [-].
    length : float or numpy.ndarray
        Exposed length [m]. Use the stationary pipe length for a separate
        wall and the parcel length for a single series path.
    outer_diameter : float or numpy.ndarray
        Diameter at the exposed surface, including any insulation [m].

    Returns
    -------
    float or numpy.ndarray
        Nusselt number based on the exposed length [-].

    Notes
    -----
    Equation numbers refer to Vargas et al. (2025), doi:10.2166/hydro.2025.023.
    Use the Churchill and Chu all-range plate correlation (23) across the
    full Rayleigh range. Switching from (22) to (23) at Ra = 10⁹ introduces
    a jump during the surface-temperature iteration. Apply the cylinder
    curvature correction (21) to the plate value for the exposed section.
    """
    rayleigh = grashof * prandtl
    plate = (
        0.825 + 0.387 * rayleigh ** (1 / 6) / (1 + (0.492 / prandtl) ** (9 / 16)) ** (8 / 27)
    ) ** 2

    # Protect only the negative exponent at equal surface and air temperatures.
    # The Rayleigh number above and the driving temperature difference stay zero.
    safe_grashof = np.maximum(grashof, 1e-10)
    curvature = 1 + 0.3 * (32**0.5 * safe_grashof ** (-0.25) * length / outer_diameter) ** 0.909
    return plate * curvature


# ==========================================================================
# Radial resistances for one water parcel
# ==========================================================================


def get_R(
    pipe: Pipe,
    package: dict,
    flow: float,
    interpolators: dict,
    g: float,
) -> tuple[float, float, float, float, float, float]:
    """
    Evaluate radial thermal resistances for one water parcel.

    Parameters
    ----------
    pipe : Pipe
        Prepared link with geometry in metres, inclination above horizontal
        in radians, material and layer properties, and ambient temperature [°C].
    package : dict
        Water volume [m³] and the current estimates of bulk, inner surface
        and outer surface temperature [°C]. The keys are ``volume``,
        ``temperature``, ``temperature_s_in`` and ``temperature_s_ex_air``.
    flow : float
        Magnitude of the link flow rate [m³/s].
    interpolators : dict
        Property functions keyed by workbook sheet name.
    g : float
        Gravitational acceleration [m/s²].

    Returns
    -------
    tuple of float
        Total resistance followed by the water film, pipe wall, insulation,
        surrounding solid and air resistances [K/W]. An absent layer has zero
        resistance. These values apply to the length occupied by the parcel.

    Notes
    -----
    A positive heat rate denotes heat passing from water to the surroundings.
    Both water-side coefficients contribute at every iteration. For a
    stationary wall with its own temperature, use ``radial_resistances``
    with ``pipe_wall_C``, even for a single parcel.

    The iteration updates surface temperatures while holding the bulk and
    ambient temperatures fixed. It returns the last estimate when the heat
    rate changes by at most 0.01 W or after 101 evaluations. It leaves the
    input parcel unchanged.
    """
    t_room = pipe.temperature_infinity
    t_bulk = package["temperature"]
    t_s_in = package["temperature_s_in"]
    t_s_ex_air = package["temperature_s_ex_air"]

    d1 = pipe.diameter
    A_cross = np.pi * d1**2 / 4
    vel = flow / A_cross if A_cross > 0 else 0.0

    # Flow and bulk temperature stay fixed during the surface iteration.
    # Re-evaluate the film properties for Gr, Pr and conductivity inside it.
    mu_bulk = get_property(t_bulk, "w_mu", interpolators)
    rho_bulk = get_property(t_bulk, "w_rho", interpolators)
    Re = vel * d1 / (mu_bulk / rho_bulk)

    P1 = np.pi * d1
    # Each parcel exchanges heat through its own share of the pipe surface.
    L_pipe = _pipe_length(pipe)
    L_package = package["volume"] / A_cross
    A1 = L_package * P1

    theta_pipe = pipe.theta

    epsilon_pipe = pipe.e_link
    d2 = d1 + 2 * epsilon_pipe
    mat_pipe = pipe.mat_pipe
    k_pipe = get_property(t_bulk, f"{mat_pipe}_k", interpolators)

    has_insulator = pipe.insulator
    epsilon_insulator = pipe.e_insulator
    k_insulator = pipe.k_insulator

    z_wall = pipe.z_wall
    k_wall = pipe.k_wall

    heat_flow = 0.0
    err = np.inf
    iteration = 0
    finished = False

    while err > 0.01 and not finished:
        # The water and air correlations use different film-temperature estimates.
        t_film_water = (t_bulk * t_s_in) ** 0.5
        t_film_air = (t_room + t_s_ex_air) / 2

        is_cooling = t_bulk > t_room

        mu_water = get_property(t_film_water, "w_mu", interpolators)
        rho_water = get_property(t_film_water, "w_rho", interpolators)
        beta_water = get_property(t_film_water, "w_beta", interpolators)
        cp_water = get_property(t_film_water, "w_cp", interpolators)
        k_water = get_property(t_film_water, "w_k", interpolators)
        nu_water = mu_water / rho_water
        Pr_water = mu_water * cp_water / k_water

        mu_air = get_property(t_film_air, "a_mu", interpolators)
        rho_air = get_property(t_film_air, "a_rho", interpolators)
        beta_air = 1 / (t_film_air + 273.15)
        cp_air = get_property(t_film_air, "a_cp", interpolators)
        k_air = get_property(t_film_air, "a_k", interpolators)
        nu_air = mu_air / rho_air
        Pr_air = mu_air * cp_air / k_air

        # Water-side natural convection uses the internal diameter below 30°.
        # Steeper pipes use the straight section and the axial component of gravity.
        if theta_pipe < np.pi / 6:
            Lc = d1
            Gr_water = g * beta_water * abs(t_bulk - t_s_in) * Lc**3 / nu_water**2
        else:
            Lc = L_pipe
            Gr_water = (
                g * np.sin(theta_pipe) * beta_water * abs(t_bulk - t_s_in) * Lc**3 / nu_water**2
            )

        Nu_natural = get_Nusselt_natural(Gr_water, Pr_water)
        Nu_forced = get_Nusselt_forced(Re, Pr_water, d1, L_pipe, is_cooling)
        h_water_convection = _water_film_coefficient(
            Nu_natural, Nu_forced, k_water, Lc, d1
        )
        if h_water_convection == 0:
            h_water_convection = 1e-10

        R_water = 1 / (h_water_convection * A1)
        R_pipe = np.log(d2 / d1) / (2 * np.pi * L_package * k_pipe)

        if has_insulator:
            d3 = d2 + 2 * epsilon_insulator
            R_insulator = np.log(d3 / d2) / (2 * np.pi * L_package * k_insulator)
        else:
            d3 = d2
            R_insulator = 0.0

        P3 = np.pi * d3
        A3 = L_package * P3

        # A surrounding solid provides the external conduction path.
        # An exposed pipe exchanges heat with the air at its outer surface.
        if pipe.wall:
            R_air = 0.0
            S_wall = 2 * np.pi * L_package / np.log(8 * z_wall / (np.pi * d3))
            R_wall = 1 / (k_wall * S_wall)
        else:
            R_wall = 0.0
            if theta_pipe < np.pi / 6:
                Lc_air = d3
                Gr_air = g * beta_air * abs(t_s_ex_air - t_room) * Lc_air**3 / nu_air**2
                Ra_air = Gr_air * Pr_air
                Nu_air = (
                    0.6 + 0.387 * Ra_air ** (1 / 6) / (1 + (0.559 / Pr_air) ** (9 / 16)) ** (8 / 27)
                ) ** 2
            else:
                Lc_air = L_package
                Gr_air = (
                    g
                    * np.sin(theta_pipe)
                    * beta_air
                    * abs(t_s_ex_air - t_room)
                    * Lc_air**3
                    / nu_air**2
                )
                Nu_air = _inclined_air_nusselt(Gr_air, Pr_air, L_package, d3)

            h_air = Nu_air * k_air / Lc_air
            R_air = 1 / (h_air * A3)

        R_overall = R_water + R_pipe + R_insulator + R_wall + R_air
        new_heat_flow = (t_bulk - t_room) / R_overall

        err = abs(new_heat_flow - heat_flow)
        heat_flow = new_heat_flow

        t_s_in = t_bulk - heat_flow * R_water
        t_s_ex_air = t_room + heat_flow * R_air

        iteration += 1
        if iteration > 100:
            finished = True

    return R_overall, R_water, R_pipe, R_insulator, R_wall, R_air


# ==========================================================================
# Vectorised radial resistance calculations
# ==========================================================================


def property_values(interpolators: dict, name: str, temperatures: np.ndarray) -> np.ndarray:
    """
    Evaluate one property across a set of water parcels.

    Parameters
    ----------
    interpolators : dict
        Property functions keyed by workbook sheet name.
    name : str
        Sheet name of the requested property.
    temperatures : numpy.ndarray
        One-dimensional array of temperatures [°C].

    Returns
    -------
    numpy.ndarray
        Values in the units of the selected table, one per temperature.
        A constant value is broadcast across the input. A function that only
        accepts a scalar is evaluated once per temperature.
    """
    function = interpolators[name]
    try:
        values = np.asarray(function(temperatures), dtype=float)
        return np.broadcast_to(values, temperatures.shape)
    except (TypeError, ValueError):
        # A user-supplied property function may only accept a scalar.
        return np.array([function(float(t)) for t in temperatures], dtype=float)


def _air_resistance(
    interpolators, outer, room, effective_g, horizontal, wall, d3, exposure_length, length
):
    """Return the local air resistance [K/W]. A surrounding solid replaces the film."""
    lc_air = np.where(horizontal, d3, exposure_length)
    film_air = (room + outer) / 2

    def prop(name):
        return property_values(interpolators, name, film_air)

    mu_air = prop("a_mu")
    rho_air = prop("a_rho")
    cp_air = prop("a_cp")
    k_air = prop("a_k")
    nu_air, pr_air = mu_air / rho_air, mu_air * cp_air / k_air
    gr_air = (
        effective_g
        / (film_air + 273.15)
        * abs(outer - room)
        * lc_air**3
        / nu_air**2
    )
    exposed = ~wall
    level = exposed & horizontal
    inclined = exposed & ~horizontal
    nusselt_air = np.zeros_like(gr_air)
    ra_level = gr_air[level] * pr_air[level]
    nusselt_air[level] = (
        0.6
        + 0.387 * ra_level ** (1 / 6) / (1 + (0.559 / pr_air[level]) ** (9 / 16)) ** (8 / 27)
    ) ** 2
    nusselt_air[inclined] = _inclined_air_nusselt(
        gr_air[inclined], pr_air[inclined], exposure_length[inclined], d3[inclined]
    )
    r_air = np.zeros_like(gr_air)
    r_air[exposed] = 1 / (
        nusselt_air[exposed]
        * k_air[exposed]
        / lc_air[exposed]
        * np.pi
        * d3[exposed]
        * length[exposed]
    )
    return r_air


def wall_exterior(interpolators, mean_wall, room, solid, geometry):
    """Calculate conductance [W/K] and the air fraction of the outside resistance.

    One fixed section has one exterior, regardless of how many water parcels
    touch its inner surface. Iterate from the predicted mean wall temperature
    for this heat step. No surface temperature is carried in with the water.
    The resistance from the wall centre to the exposed surface includes
    the outer half of the wall, any insulation and any surrounding solid.
    The area and the 0.01 W tolerance both refer to the whole section.
    """
    effective_g, horizontal, wall, diameter, length = geometry
    outer = mean_wall.copy()
    previous = np.zeros_like(outer)
    conductance = np.empty_like(outer)
    fraction = np.empty_like(outer)
    ids = np.arange(len(outer))
    for iteration in range(101):
        air = _air_resistance(
            interpolators, outer[ids], room[ids], effective_g[ids], horizontal[ids],
            wall[ids], diameter[ids], length[ids], length[ids],
        )
        conductance[ids] = 1 / (solid[ids] + air)
        fraction[ids] = air * conductance[ids]
        difference = mean_wall[ids] - room[ids]
        heat = difference * conductance[ids]
        outer[ids] = room[ids] + heat * air
        repeat = abs(heat - previous[ids]) > 0.01 if iteration else difference != 0
        previous[ids] = heat
        ids = ids[repeat]
        if not len(ids):
            break
    return conductance, fraction


def radial_resistances(
    links: Sequence[Pipe],
    packages: Sequence[dict],
    flows: Sequence[float],
    interpolators: dict,
    gravity: float,
    *,
    pipe_wall_C=None,
) -> list[tuple[float, float, float, float, float, float]]:
    """
    Evaluate radial thermal resistances for several parcels together.

    Parameters
    ----------
    links : sequence of Pipe
        Prepared pipe links, one per parcel. Repeat a link for each of its
        parcels. Keep the same order in all three input sequences.
    packages : sequence of dict
        Parcel states with the same fields and units as in ``get_R``.
    flows : sequence of float
        Flow magnitudes [m³/s], one for each parcel.
    interpolators : dict
        Property functions keyed by workbook sheet name.
    gravity : float
        Gravitational acceleration [m/s²].
    pipe_wall_C : array, optional
        Fixed pipe-section temperatures [°C] during film iteration. Each
        radial stack is split at half its cylindrical wall resistance.
        A zero-thickness pipe retains the single path to the environment.

    Returns
    -------
    list of tuple
        One result per input parcel, in input order. Each tuple contains
        the total, water film, pipe wall, insulation, surrounding solid and
        air resistances [K/W], as in ``get_R``.

    Notes
    -----
    As in ``get_R``, the water film includes both natural and forced
    contributions at every flow rate. Each parcel's bulk temperature
    sets its Reynolds number for this call. Surface updates change the
    film properties used for Gr, Pr and conductivity.

    With a separate stationary wall, the inner path includes the water
    film and half the wall resistance.
    The outer path includes the remaining half and the external layers.
    Each path stops independently when successive heat rates differ by
    at most the parcel's share of 0.01 W for that stationary section.
    The share equals the fraction of wall area in contact with the water.
    A series path without a wall store retains 0.01 W per parcel.
    The iteration returns the last estimate after at most 101 evaluations.
    """
    result = _radial_array(links, packages, flows, interpolators, gravity, pipe_wall_C)
    return [tuple(row) for row in result]


def _radial_array(
    links, packages, flows, interpolators, gravity, pipe_wall_C, *, defer_air=False
):
    """Evaluate parcel resistances. With defer_air, all parcels must have a wall store.

    In that case only columns 1–4 are used. The stationary wall exterior
    is evaluated once per section after the water conductances are known.
    """
    if not links:
        return np.empty((0, 6))

    def values(attribute):
        return np.array([getattr(link, attribute) for link in links], dtype=float)

    # Surface temperatures change by fractions of a degree during iteration,
    # even when the caller supplies whole degrees for the initial estimates.
    bulk = np.array([p["temperature"] for p in packages], dtype=float)
    inner = np.array([p["temperature_s_in"] for p in packages], dtype=float)
    outer = np.array([p["temperature_s_ex_air"] for p in packages], dtype=float)
    room, diameter, theta = (
        values("temperature_infinity"),
        values("diameter"),
        values("theta"),
    )
    length = np.array([p["volume"] for p in packages]) / (np.pi * diameter**2 / 4)
    # The area follows the parcel. The entrance correction and the inclined
    # natural-convection length remain fixed when the parcel splits or moves.
    section = np.array([_pipe_length(link) for link in links], dtype=float)
    velocity = np.asarray(flows) / (np.pi * diameter**2 / 4)
    # Fix the bulk Reynolds number before iterating the film.
    mu_bulk = property_values(interpolators, "w_mu", bulk)
    rho_bulk = property_values(interpolators, "w_rho", bulk)
    re_bulk = velocity * diameter / (mu_bulk / rho_bulk)

    d2 = diameter + 2 * values("e_link")
    d3 = d2 + 2 * values("e_insulator")
    insulated = np.array([p.insulator for p in links])
    d3 = np.where(insulated, d3, d2)
    wall = np.array([p.wall for p in links], dtype=bool)
    materials = np.array([p.mat_pipe for p in links])
    split = pipe_wall_C is not None
    solid_temperature = bulk if not split else np.asarray(pipe_wall_C, dtype=float)
    separate = (d2 > diameter) & split
    exposure_length = np.where(separate, values("length"), length) if split else length
    # A parcel covers only a fraction of a stationary thermal section.
    # Give it that fraction of the section's 0.01 W convergence tolerance.
    tolerance = np.full(len(links), 0.01)
    tolerance[separate] *= length[separate] / exposure_length[separate]
    if split:
        inner[separate] = solid_temperature[separate]
        outer[separate] = solid_temperature[separate]
        outflow = np.zeros(len(links))
        outer_done = np.zeros(len(links), dtype=bool)
        inner_done = np.zeros(len(links), dtype=bool)
    k_pipe = np.empty(len(links))
    # A batch may include pipes made of different materials.
    for material in set(materials):
        selected = materials == material
        k_pipe[selected] = property_values(
            interpolators, material + "_k", solid_temperature[selected]
        )
    r_pipe = np.log(d2 / diameter) / (2 * np.pi * length * k_pipe)
    r_insulation = np.zeros(len(links))
    r_insulation[insulated] = np.log(d3[insulated] / d2[insulated]) / (
        2 * np.pi * length[insulated] * values("k_insulator")[insulated]
    )
    r_wall = np.zeros(len(links))
    r_wall[wall] = np.log(8 * values("z_wall")[wall] / (np.pi * d3[wall])) / (
        2 * np.pi * length[wall] * values("k_wall")[wall]
    )
    # Apply the same 30° switch to water and air as in the scalar calculation.
    horizontal = theta < np.pi / 6
    lc = np.where(horizontal, diameter, section)
    effective_g = np.where(horizontal, gravity, gravity * np.sin(theta))
    cooling = bulk > np.where(separate, solid_temperature, room)
    heat = np.zeros(len(links))
    active = np.ones(len(links), dtype=bool)
    result = np.empty((len(links), 6))
    if defer_air:
        if not np.all(separate):
            raise ValueError("Deferred air exchange requires a separate stationary wall.")
        result[:, 0] = result[:, 5] = np.nan
        result[:, 2], result[:, 3], result[:, 4] = r_pipe, r_insulation, r_wall
    for iteration in range(101):
        # Only update parcels that still need another heat-rate estimate.
        indices = np.flatnonzero(active)
        if not len(indices):
            break
        film_water = np.sqrt(bulk[indices] * inner[indices])

        def prop(name, temperatures):
            return property_values(interpolators, name, temperatures)

        mu = prop("w_mu", film_water)
        rho = prop("w_rho", film_water)
        beta = prop("w_beta", film_water)
        cp = prop("w_cp", film_water)
        k = prop("w_k", film_water)
        nu, pr = mu / rho, mu * cp / k
        re = re_bulk[indices]
        gr = (
            effective_g[indices]
            * beta
            * abs(bulk[indices] - inner[indices])
            * lc[indices] ** 3
            / nu**2
        )
        ra = np.maximum(gr * pr, 1e4)
        nu_natural = np.where(ra >= 4.545e9, 0.021 * ra**0.4, 0.59 * ra**0.25)
        nu_forced = get_Nusselt_forced(
            re, pr, diameter[indices], section[indices], cooling[indices]
        )
        h = _water_film_coefficient(
            nu_natural, nu_forced, k, lc[indices], diameter[indices]
        )
        h[h == 0] = 1e-10
        r_water = 1 / (h * np.pi * diameter[indices] * length[indices])
        if defer_air:
            # Only the inner film depends on the individual parcel state.
            half = r_pipe[indices] / 2
            delta = bulk[indices] - solid_temperature[indices]
            new_heat = delta / (r_water + half)
            change = abs(new_heat - heat[indices])
            active[indices] = change > tolerance[indices] if iteration else delta != 0
            heat[indices] = new_heat
            inner[indices] = bulk[indices] - new_heat * r_water
            result[indices, 1] = r_water
            continue
        r_air = _air_resistance(
            interpolators, outer[indices], room[indices], effective_g[indices],
            horizontal[indices], wall[indices], d3[indices], exposure_length[indices],
            length[indices],
        )
        if split and iteration:
            # At fixed wall temperature, the two films converge independently.
            # Keep each converged resistance while the other side settles.
            r_water = np.where(inner_done[indices], result[indices, 1], r_water)
            r_air = np.where(outer_done[indices], result[indices, 5], r_air)
        resistance = r_water + r_pipe[indices] + r_insulation[indices] + r_wall[indices] + r_air
        new_heat = (bulk[indices] - room[indices]) / resistance
        error = abs(new_heat - heat[indices])
        loss = new_heat
        if split:
            # The two fluxes differ whenever the stationary wall stores heat.
            # Only the area is apportioned by parcel for ambient exchange.
            mid = solid_temperature[indices]
            half = r_pipe[indices] / 2
            use = separate[indices]
            outside = half + r_insulation[indices] + r_wall[indices] + r_air
            loss = np.divide(mid - room[indices], outside, out=new_heat.copy(), where=use)
            new_heat = np.where(use, (bulk[indices] - mid) / (r_water + half), new_heat)
            water_error = abs(new_heat - heat[indices])
            air_error = abs(loss - outflow[indices])
            if iteration == 0:
                # Compare two actual estimates unless the driving difference is zero.
                water_error[use & (bulk[indices] != mid)] = np.inf
                air_error[use & (mid != room[indices])] = np.inf
            inner_done[indices] = use & (water_error <= tolerance[indices])
            outer_done[indices] = use & (air_error <= tolerance[indices])
            error = np.maximum(water_error, air_error)
            outflow[indices] = loss
        heat[indices] = new_heat
        inner[indices] = bulk[indices] - new_heat * r_water
        outer[indices] = room[indices] + loss * r_air
        result[indices] = np.column_stack(
            (
                resistance,
                r_water,
                r_pipe[indices],
                r_insulation[indices],
                r_wall[indices],
                r_air,
            )
        )
        active[indices] = error > tolerance[indices]
    return result
