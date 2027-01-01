"""Initialise water parcels and advance transport and heat exchange."""

from __future__ import annotations

import heapq
from bisect import bisect_right
from collections import Counter
from copy import copy
from dataclasses import dataclass, replace
from dataclasses import field as data_field
from itertools import combinations, groupby
from math import cos, fsum, hypot, isfinite, radians, ulp
from time import perf_counter

import networkx as nx
import numpy as np
from scipy.sparse import csr_matrix, diags
from scipy.sparse.linalg import spsolve

from .properties import (
    _radial_array,
    get_pipe_properties,
    get_property,
    get_R,
    property_values,
    radial_resistances,
    wall_exterior,
)

# ==========================================================================
# Implicit time-step limits
# ==========================================================================


def equilibrium_link_allowances(cells, capacities, temperatures, operator, floor_K):
    """Capacity-weighted pair equilibria, conductance-weighted at junctions.

    For one isolated finite pair this gives |T_equilibrium - T_old|. A heater,
    room, or fixed-temperature source is a thermostatted boundary. At multiple
    interfaces there is no unique pair equilibrium: combine the signed target
    excursions using their actual conductances, then average their magnitudes
    by heat capacity within each physical link. Apply the absolute floor last.
    These local targets are excursion scales, not the network's final state.
    """
    _, _, source_g, source_gt, edges, _ = operator
    size = len(cells)
    numerator = np.zeros(size)
    conductances = np.zeros(size)
    mutable = np.array([c.link.thermal_kind != "heater" for c in cells])
    for i, j, g in edges:
        if mutable[i] and mutable[j]:
            # Write increments directly to avoid subtracting almost equal
            # large absolute temperatures when the pair is nearly uniform.
            difference = temperatures[j] - temperatures[i]
            ci, cj = capacities[i], capacities[j]
            numerator[i] += g * (cj / (ci + cj)) * difference
            numerator[j] -= g * (ci / (ci + cj)) * difference
        elif mutable[i]:
            numerator[i] += g * (temperatures[j] - temperatures[i])
        elif mutable[j]:
            numerator[j] += g * (temperatures[i] - temperatures[j])
        conductances[i] += g
        conductances[j] += g
    numerator += source_gt - source_g * temperatures
    conductances += source_g
    for i, c in enumerate(cells):
        if c.radial_resistances is not None:
            g = 1 / c.radial_resistances[0]
            numerator[i] += g * (c.link.temperature_infinity - temperatures[i])
            conductances[i] += g
    excursion = np.divide(numerator, conductances, out=np.zeros(size), where=conductances > 0)
    totals, weights = {}, {}
    for i, c in enumerate(cells):
        if not mutable[i]:
            continue
        n = c.link.name
        totals[n] = totals.get(n, 0.0) + capacities[i] * abs(excursion[i])
        weights[n] = weights.get(n, 0.0) + capacities[i]
    return {n: max(float(floor_K), totals[n] / weights[n]) for n in weights}


def scaled_element_change(cells, capacities, old, trial, allowances):
    totals, weights = {}, {}
    for i, c in enumerate(cells):
        if c.link.thermal_kind == "heater":
            continue
        n = c.link.name
        totals[n] = totals.get(n, 0.0) + capacities[i] * abs(trial[i] - old[i])
        weights[n] = weights.get(n, 0.0) + capacities[i]
    return max((totals[n] / weights[n] / allowances[n] for n in weights), default=0.0)


# ==========================================================================
# Heat exchange between water, pipe walls and surroundings
# ==========================================================================


# Empirical multiplier for axial buoyancy exchange in the standard model.
AXIAL_CONVECTION_FACTOR = 2.5e-4


@dataclass(frozen=True)
class ThermalOptions:
    radial: bool = True
    axial_conduction: bool = True
    axial_convection: bool = True
    internal_axial_conduction: bool = True
    internal_axial_convection: bool = True
    axial_convection_mode: str = "stagnant_only"
    richardson_threshold: float = 0.1
    max_temperature_change_K: float = 0.1
    stability_safety: float = 0.8
    min_substep_s: float = 1e-10
    max_substeps: int = 100000
    bound_tolerance_K: float = 1e-9
    merge_temperature_tolerance_C: float | None = 0.1
    merge_adjacent_packages: bool = False
    integration_method: str = "explicit"
    implicit_step_control: str = "absolute_change"
    # Plan coordinates use drawing units. WNTR already supplies elevations in metres.
    orientation_map_units_per_metre: float = 1.0
    # Grouped links can use the full physical length for the buoyancy criterion.
    inclined_run_length_m_by_link: dict[str, float] = data_field(default_factory=dict)
    # Map each upper node to the ordered pipe IDs of one straight descent.
    buoyancy_entry_zone_runs: dict[str, tuple[str, ...]] = data_field(default_factory=dict)
    # Exact requires a mesh boundary. Volume places it inside the original
    # link. Whole-cell retains the original rounded entrance for comparisons.
    buoyancy_entry_zone_mode: str = "exact"

    source_boundary_axial_conduction: bool = False
    # One fixed wall store per thermal section, shared by its current parcels.
    separate_pipe_wall: bool = False

    @classmethod
    def standard(cls, plan_units_per_metre=1.0):
        """Use the same heat balance in every project, including in-memory runs."""
        return cls(
            orientation_map_units_per_metre=plan_units_per_metre,
            integration_method="implicit",
            separate_pipe_wall=True,
            merge_adjacent_packages=True,
            axial_convection_mode="richardson",
            implicit_step_control="equilibrium_scaled",
        )

    @classmethod
    def for_network(cls, wn, inputs, plan_units_per_metre=1.0):
        """Group successive inclined sections using the project's drawing scale."""
        options = cls.standard(plan_units_per_metre)
        lengths, descents = detect_inclined_runs(
            wn, inputs, plan_units_per_metre=plan_units_per_metre
        )
        if not descents:
            return options
        return replace(options, inclined_run_length_m_by_link=lengths,
                       buoyancy_entry_zone_runs=descents, buoyancy_entry_zone_mode="volume")

    def __post_init__(self):
        if self.separate_pipe_wall and self.integration_method != "implicit":
            raise ValueError("Separate pipe walls require implicit integration.")
        if self.implicit_step_control not in {"absolute_change", "equilibrium_scaled"}:
            raise ValueError("implicit_step_control must be absolute_change or equilibrium_scaled.")
        if (
            self.implicit_step_control == "equilibrium_scaled"
            and self.integration_method != "implicit"
        ):
            raise ValueError("equilibrium_scaled currently requires implicit heat integration.")
        if not isinstance(self.source_boundary_axial_conduction, bool):
            raise ValueError("source_boundary_axial_conduction must be Boolean.")
        if not isinstance(self.axial_convection_mode, str) or self.axial_convection_mode not in {
            "stagnant_only",
            "richardson",
        }:
            raise ValueError("axial_convection_mode must be stagnant_only or richardson.")
        if (
            isinstance(self.richardson_threshold, bool)
            or not isinstance(self.richardson_threshold, (int, float, np.number))
            or not np.isfinite(self.richardson_threshold)
            or self.richardson_threshold < 0
        ):
            raise ValueError("richardson_threshold must be finite and nonnegative.")
        scale = self.orientation_map_units_per_metre
        if (
            isinstance(scale, bool)
            or not isinstance(scale, (int, float))
            or not np.isfinite(scale)
            or scale <= 0
        ):
            raise ValueError("orientation_map_units_per_metre must be finite and positive.")
        runs = self.inclined_run_length_m_by_link
        if not isinstance(runs, dict) or any(
            not isinstance(k, str)
            or not k
            or isinstance(v, bool)
            or not isinstance(v, (int, float))
            or not np.isfinite(v)
            or v <= 0
            for k, v in runs.items()
        ):
            raise ValueError(
                "inclined_run_length_m_by_link must map pipe IDs to positive lengths in metres."
            )
        object.__setattr__(self, "inclined_run_length_m_by_link", dict(runs))
        entries = self.buoyancy_entry_zone_runs
        if self.buoyancy_entry_zone_mode not in {"exact", "whole_cell", "volume"}:
            raise ValueError("buoyancy_entry_zone_mode must be exact, whole_cell or volume.")
        if self.buoyancy_entry_zone_mode == "volume" and not self.separate_pipe_wall:
            raise ValueError("Volume-based entrances require separate pipe walls.")
        if not isinstance(entries, dict) or any(
            not isinstance(n, str)
            or not n
            or not isinstance(chain, (list, tuple))
            or not chain
            or any(not isinstance(k, str) or k not in runs for k in chain)
            for n, chain in entries.items()
        ):
            raise ValueError(
                "buoyancy_entry_zone_runs must map upper nodes to ordered inclined-run pipe IDs."
            )
        ids = [k for chain in entries.values() for k in chain]
        if len(set(ids)) != len(ids):
            raise ValueError("A buoyancy entry zone pipe may occur in only one run.")
        object.__setattr__(
            self, "buoyancy_entry_zone_runs", {n: tuple(c) for n, c in entries.items()}
        )
        for name in ("internal_axial_conduction", "internal_axial_convection"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be true or false.")
        if self.integration_method not in {"explicit", "implicit"}:
            raise ValueError("integration_method must be explicit or implicit.")
        for name in ("max_temperature_change_K", "min_substep_s", "bound_tolerance_K"):
            value = getattr(self, name)
            if not np.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive.")
        if not 0 < self.stability_safety < 1:
            raise ValueError("stability_safety must be strictly between zero and one.")
        if (
            isinstance(self.max_substeps, bool)
            or int(self.max_substeps) != self.max_substeps
            or self.max_substeps < 1
        ):
            raise ValueError("max_substeps must be a positive integer.")
        tolerance = self.merge_temperature_tolerance_C
        if tolerance is not None and (not np.isfinite(tolerance) or tolerance < 0):
            raise ValueError(
                "merge_temperature_tolerance_C must be None or finite and nonnegative."
            )


@dataclass(frozen=True)
class HeatStepSummary:
    elapsed_s: float
    accepted_substeps: int
    rejected_substeps: int
    minimum_substep_s: float
    net_heat_J: dict[str, float]
    radial_heat_out_J: dict[str, float]
    heater_heat_J: dict[str, float]
    boundary_heat_J: float
    maximum_balance_residual_J: float


@dataclass
class _Cell:
    link: object
    package: dict
    temperature: float
    capacity: float
    half_conductance: float
    area: float
    rho_cp: float
    beta: float
    nu: float
    reynolds: float
    radial_resistances: tuple | None


def _positive(value, description, *, zero=False):
    if not np.isfinite(value) or value < 0 or (value == 0 and not zero):
        raise ValueError(
            f"{description} must be finite and {'nonnegative' if zero else 'positive'}."
        )
    return float(value)


def _physical_packages(link):
    if link.start_node_packages == link.start_node_name:
        return link.packages
    return list(reversed(link.packages))


def _components(wn, *, omit=()):
    """Collapse zero-volume accessories, retaining the existing thermal idealisation."""
    parent = {name: name for name in wn.node_name_list}

    def find(name):
        while parent[name] != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    for name, link in wn.links():
        if name in omit:
            continue
        if link.link_type != "Pipe" or link.thermal_kind in {"boundary", "excluded"}:
            a, b = find(link.start_node_name), find(link.end_node_name)
            parent[b] = a
    return {name: find(name) for name in parent}


class _BuoyancyPaths:
    """Track which pipe ends can exchange water by buoyancy at each junction.

    Conduction keeps the original junctions. For buoyancy, collapse the
    permanent connections once, then join the sides of open valves.
    A check valve (CV) sits at the pipe's downstream end in INP order.
    Its upstream side belongs to the pipe, even at a multi-branch tee.
    """

    def __init__(self, wn, components):
        valves = {name: v for name, v in wn.valves() if v.valve_type == "FCV"}
        # A seat labels one port for buoyancy only. It creates no thermal
        # storage, no new hydraulic node and no split in the pipe volume.
        self.seats = {
            (name, pipe.end_node_name): ("cv", name)
            for name, pipe in wn.pipes()
            if pipe.check_valve and pipe.thermal_kind in {"pipe", "heater"}
        }
        self.valves = {}
        self.sides = {}
        self.groups = {}
        self.closed = ()
        if not valves and not self.seats:
            return
        fixed = _components(wn, omit=valves) if valves else components
        affected = set()
        for name, valve in valves.items():
            a, b = valve.start_node_name, valve.end_node_name
            if fixed[a] != fixed[b]:
                self.valves[name] = (fixed[a], fixed[b])
                affected.add(components[a])
        for (name, node), seat in self.seats.items():
            self.valves[name] = (seat, fixed[node])
            affected.add(components[node])
        self.sides = {n: fixed[n] for n, root in components.items() if root in affected}
        self.sides.update((seat, seat) for seat in self.seats.values())

    def port(self, pipe, node):
        """Use the pipe side of a check valve only at its physical end."""
        return self.seats.get((pipe.name, node), node)

    def update(self, status):
        """Reuse the partition until the hydraulic closure pattern changes."""
        if not self.valves:
            return
        # Coupled solves supply EPANET status names. WNTR tables may use
        # status code zero. Neither a zero setting nor zero flow implies closure.
        closed = () if status is None else tuple(
            name for name in self.valves if status.get(name) in ("CLOSED", 0)
        )
        if closed == self.closed:
            return
        self.closed = closed
        if not closed:
            self.groups = {}
            return

        parent = {v: v for v in self.sides.values()}

        def root(v):
            while v != parent[v]:
                parent[v] = parent[parent[v]]
                v = parent[v]
            return v

        blocked = set(closed)
        for name, (a, b) in self.valves.items():
            if name not in blocked:
                parent[root(a)] = root(b)
        self.groups = {n: root(side) for n, side in self.sides.items()}


def _boundary_temperatures(ctx, components):
    """Use explicit source temperatures in preference to the reservoir default."""
    boundaries = {}
    connectors = {}
    for name, link in ctx.wn.pipes():
        if link.thermal_kind != "boundary":
            continue
        # The downstream end of a virtual connector is the physical source.
        # One thermal junction cannot impose two different temperatures.
        root = components[link.end_node_name]
        temperature = float(link.source_temperature)
        if root in boundaries and boundaries[root] != temperature:
            raise ValueError(
                "Conflicting source temperatures on one thermal junction. "
                f"Check {connectors[root]} ({boundaries[root]} °C) and {name} "
                f"({temperature} °C)."
            )
        boundaries[root] = temperature
        connectors[root] = name
    for name, _ in ctx.wn.reservoirs():
        boundaries.setdefault(components[name], float(ctx.source_temperature))
    return boundaries


def _snapshot_scalar(ctx, flows, options):
    cells, port_lists, interiors = [], {}, []
    components = getattr(ctx, "_thermal_components", None) or _components(ctx.wn)
    for name in sorted(ctx.wn.pipe_name_list):
        link = ctx.wn.get_link(name)
        if link.thermal_kind not in {"pipe", "heater"}:
            continue
        area = np.pi * link.diameter**2 / 4
        wall_area = np.pi * ((link.diameter + 2 * link.e_link) ** 2 - link.diameter**2) / 4
        indices = []
        for package in _physical_packages(link):
            if link.thermal_kind == "heater":
                package["temperature"] = link.heater_temperature
            temperature = float(package["temperature"])
            if not np.isfinite(temperature):
                raise ValueError(f"{name}: nonfinite starting temperature.")
            package["old_temperature"] = temperature
            volume = _positive(package["volume"], f"{name} parcel volume")
            length = volume / area
            rho = _positive(get_property(temperature, "w_rho", ctx.interpolators), "water density")
            cp = _positive(
                get_property(temperature, "w_cp", ctx.interpolators),
                "water heat capacity",
            )
            capacity = rho * cp * volume
            conductivity_area = 0.0
            if options.axial_conduction:
                conductivity_area = (
                    _positive(
                        get_property(temperature, "w_k", ctx.interpolators),
                        "water conductivity",
                    )
                    * area
                )
            if wall_area > 0:
                mat = link.mat_pipe
                wall_rho = _positive(
                    get_property(temperature, mat + "_rho", ctx.interpolators),
                    "wall density",
                )
                wall_cp = _positive(
                    get_property(temperature, mat + "_cp", ctx.interpolators),
                    "wall heat capacity",
                )
                capacity += wall_rho * wall_cp * wall_area * length
                if options.axial_conduction:
                    conductivity_area += (
                        _positive(
                            get_property(temperature, mat + "_k", ctx.interpolators),
                            "wall conductivity",
                        )
                        * wall_area
                    )
            nu, beta, reynolds = 1.0, 0.0, 0.0
            if options.axial_convection:
                nu = _positive(
                    get_property(temperature, "w_mu", ctx.interpolators) / rho,
                    "water kinematic viscosity",
                )
                beta = _positive(
                    get_property(temperature, "w_beta", ctx.interpolators),
                    "axial-model expansion coefficient",
                    zero=True,
                )
                reynolds = abs(flows.get(name, 0.0)) / area * link.diameter / nu
            resistances = None
            if options.radial and link.thermal_kind != "heater":
                resistances = get_R(
                    link,
                    package,
                    abs(flows.get(name, 0.0)),
                    ctx.interpolators,
                    ctx.gravity,
                )
                _positive(resistances[0], f"{name} radial resistance")
            indices.append(len(cells))
            cells.append(
                _Cell(
                    link,
                    package,
                    temperature,
                    capacity,
                    2 * conductivity_area / length,
                    area,
                    rho * cp,
                    beta,
                    nu,
                    reynolds,
                    resistances,
                )
            )
        if not indices:
            raise ValueError(f"{name}: a physical pipe needs at least one parcel.")
        if (options.axial_conduction and options.internal_axial_conduction) or (
            options.axial_convection and options.internal_axial_convection
        ):
            interiors.extend((a, b, None) for a, b in zip(indices[:-1], indices[1:]))
        for node, index in (
            (link.start_node_name, indices[0]),
            (link.end_node_name, indices[-1]),
        ):
            port = ctx._buoyancy.port(link, node)
            port_lists.setdefault(components[node], []).append((index, port))
    return (
        cells,
        port_lists,
        interiors,
        components,
        _boundary_temperatures(ctx, components),
    )


def _snapshot(ctx, flows, options):
    """Batch independent property evaluations on larger physical meshes."""
    count = sum(len(p.packages) for _, p in ctx.wn.pipes())
    if count < 32:
        return _snapshot_scalar(ctx, flows, options)
    components = getattr(ctx, "_thermal_components", None) or _components(ctx.wn)
    records, ports, interiors = [], {}, []
    for name in sorted(ctx.wn.pipe_name_list):
        link = ctx.wn.get_link(name)
        if link.thermal_kind not in {"pipe", "heater"}:
            continue
        indices = []
        for package in _physical_packages(link):
            if link.thermal_kind == "heater":
                package["temperature"] = link.heater_temperature
            package["old_temperature"] = package["temperature"]
            indices.append(len(records))
            records.append((link, package))
        if not indices:
            raise ValueError(f"{name}: a physical pipe needs at least one parcel.")
        if (options.axial_conduction and options.internal_axial_conduction) or (
            options.axial_convection and options.internal_axial_convection
        ):
            interiors.extend((a, b, None) for a, b in zip(indices[:-1], indices[1:]))
        for node, index in (
            (link.start_node_name, indices[0]),
            (link.end_node_name, indices[-1]),
        ):
            port = ctx._buoyancy.port(link, node)
            ports.setdefault(components[node], []).append((index, port))
    links, packages = zip(*records)
    temperatures = np.array([p["temperature"] for p in packages], dtype=float)
    volumes = np.array([p["volume"] for p in packages], dtype=float)

    def positive(values, description, *, zero=False):
        if not np.isfinite(values).all() or np.any(values < 0 if zero else values <= 0):
            raise ValueError(
                f"{description} must be finite and {'nonnegative' if zero else 'positive'}."
            )
        return values

    if not np.isfinite(temperatures).all():
        raise ValueError("Nonfinite starting parcel temperature.")
    positive(volumes, "Parcel volume")
    diameter = np.array([p.diameter for p in links])
    area = np.pi * diameter**2 / 4
    length = volumes / area
    wall_area = (
        np.pi * ((diameter + 2 * np.array([p.e_link for p in links])) ** 2 - diameter**2) / 4
    )

    def prop(name, values=temperatures):
        return property_values(ctx.interpolators, name, values)

    rho = positive(prop("w_rho"), "water density")
    cp = positive(prop("w_cp"), "water heat capacity")
    capacity = rho * cp * volumes
    conductance_area = (
        positive(prop("w_k"), "water conductivity") * area
        if options.axial_conduction
        else np.zeros(len(records))
    )
    materials = np.array([p.mat_pipe for p in links])
    for material in set(materials):
        selected = (materials == material) & (wall_area > 0)
        if not selected.any():
            continue
        wall_rho = positive(prop(material + "_rho", temperatures[selected]), "wall density")
        wall_cp = positive(prop(material + "_cp", temperatures[selected]), "wall heat capacity")
        capacity[selected] += wall_rho * wall_cp * wall_area[selected] * length[selected]
        if options.axial_conduction:
            wall_k = positive(prop(material + "_k", temperatures[selected]), "wall conductivity")
            conductance_area[selected] += wall_k * wall_area[selected]
    nu, beta, reynolds = (
        np.ones(len(records)),
        np.zeros(len(records)),
        np.zeros(len(records)),
    )
    if options.axial_convection:
        nu = positive(prop("w_mu") / rho, "water kinematic viscosity")
        beta = positive(prop("w_beta"), "axial-model expansion coefficient", zero=True)
        reynolds = np.array([abs(flows.get(p.name, 0)) for p in links]) / area * diameter / nu
    resistances = [None] * len(records)
    if options.radial:
        indices = [i for i, p in enumerate(links) if p.thermal_kind != "heater"]
        batch = radial_resistances(
            [links[i] for i in indices],
            [packages[i] for i in indices],
            [abs(flows.get(links[i].name, 0)) for i in indices],
            ctx.interpolators,
            ctx.gravity,
        )
        positive(np.array([r[0] for r in batch]), "radial resistance")
        for i, resistance in zip(indices, batch):
            resistances[i] = resistance
    cells = [
        _Cell(
            link,
            package,
            float(temperatures[i]),
            float(capacity[i]),
            float(2 * conductance_area[i] / length[i]),
            float(area[i]),
            float(rho[i] * cp[i]),
            float(beta[i]),
            float(nu[i]),
            float(reynolds[i]),
            resistances[i],
        )
        for i, (link, package) in enumerate(records)
    ]
    return cells, ports, interiors, components, _boundary_temperatures(ctx, components)


def _port_allows(cell, component, components, *, hot):
    if cell.link.thermal_kind == "heater":
        # A vessel axis represents storage geometry, not the small inlet nozzle.
        return True
    if getattr(cell.link, "_entry_sections", None):
        # The upper port is in the entry zone. The lower port can supply
        # cold water only. Internal faces are handled by the wall solver.
        return not hot or components[cell.link.entry_upper_node] == component
    high = cell.link.high_node
    if high[0] is None:
        return True
    joint_is_high = any(components[node] == component for node in high)
    return joint_is_high if hot else not joint_is_high


def _buoyancy_candidate(ctx, a, b, component, components):
    """Potential conductance and Ri, shared by both selectable convection modes."""
    difference = abs(a.temperature - b.temperature)
    if difference == 0:
        return 0.0, None
    hot, cold = (a, b) if a.temperature > b.temperature else (b, a)
    if component is None:
        # Interior parcels are ordered from the physical start to physical end.
        link = a.link
        if link.high_node[0] is not None:
            start_is_high = link.start_node_name in link.high_node
            hot_is_first = hot is a
            if hot_is_first == start_is_high:
                return 0.0, None  # Stable stratification: hot lies above cold.
    elif not (
        _port_allows(hot, component, components, hot=True)
        and _port_allows(cold, component, components, hot=False)
    ):
        return 0.0, None
    diameter = min(a.link.diameter, b.link.diameter)

    def effective_g(cell):
        theta = cell.link.theta
        return (
            ctx.gravity
            if cell.link.thermal_kind == "heater" or theta < np.pi / 6
            else ctx.gravity * np.sin(theta)
        )

    ga, gb = effective_g(a), effective_g(b)
    reynolds = (a.reynolds + b.reynolds) / 2
    grashof = (ga * a.beta / a.nu**2 + gb * b.beta / b.nu**2) * difference * diameter**3 / 2
    richardson = grashof / reynolds**2 if reynolds > 0 else None
    velocity = ctx.factor * min(ga * a.beta / a.nu, gb * b.beta / b.nu) * diameter**2 * difference
    # Each direction occupies half of the limiting, smaller connection area.
    exchange_flow = velocity * min(a.area, b.area) / 2
    return exchange_flow * (a.rho_cp + b.rho_cp) / 2, richardson


def _convective_conductance(ctx, a, b, component, components, options):
    # Default: only stagnant pairs exchange. Optional Richardson mode restores
    # the existing model's Ri gate at flowing interfaces, retaining geometry
    # and smaller-diameter/area rules. No hydraulic flow is altered here.
    flowing = a.reynolds > 0 or b.reynolds > 0
    if flowing and options.axial_convection_mode == "stagnant_only":
        return 0.0
    conductance, richardson = _buoyancy_candidate(ctx, a, b, component, components)
    if flowing and (richardson is None or richardson <= options.richardson_threshold):
        return 0.0
    return conductance


def suppressed_convection_diagnostics(ctx, flows_m3_s, *, link_status=None):
    """Sampled Ri eligibility at inter-element interfaces with through-flow.

    The former criterion used the mean Reynolds number and mean Grashof number
    of the two endpoint parcels. Ri > 0.1 plus the orientation gate is a flag
    for model eligibility, not evidence that actual counterflow occurs. The
    default mode omits this exchange; Richardson mode can enable it. These
    hydraulic-interval-start samples are not an integration of exchanged heat.
    Internal parcel interfaces and wholly stagnant pairs are excluded here.
    """
    if not ctx.thermal_options.axial_convection:
        return []
    ctx._buoyancy.update(link_status)
    groups = ctx._buoyancy.groups
    diagnostic_options = replace(ctx.thermal_options, radial=False, axial_conduction=False)
    cells, ports, _, components, boundaries = _snapshot(ctx, flows_m3_s, diagnostic_options)
    records = []
    for component, indices in ports.items():
        if component in boundaries:
            continue
        for (i, u), (j, v) in combinations(indices, 2):
            if groups and groups.get(u) != groups.get(v):
                continue
            a, b = cells[i], cells[j]
            if a.link.name == b.link.name or not (a.reynolds > 0 or b.reynolds > 0):
                continue
            conductance, richardson = _buoyancy_candidate(ctx, a, b, component, components)
            if richardson is None:
                continue
            names = tuple(sorted((a.link.name, b.link.name)))
            records.append(
                dict(
                    junction=component,
                    pipe_a=names[0],
                    pipe_b=names[1],
                    flow_state=(
                        "flowing_flowing"
                        if a.reynolds > 0 and b.reynolds > 0
                        else "flowing_stagnant"
                    ),
                    richardson=float(richardson),
                    flagged=bool(
                        richardson > ctx.thermal_options.richardson_threshold and conductance > 0
                    ),
                    exchange_enabled=bool(
                        ctx.thermal_options.axial_convection_mode == "richardson"
                        and richardson > ctx.thermal_options.richardson_threshold
                        and conductance > 0
                    ),
                    temperature_difference_C=abs(a.temperature - b.temperature),
                )
            )
    return records


def _rates(ctx, cells, ports, interiors, components, boundaries, options, *, operator=False):
    count = len(cells)
    temperatures = np.array([cell.temperature for cell in cells])
    net = np.zeros(count)
    diagonal = np.zeros(count)
    radial_out = np.zeros(count)
    lower, upper = temperatures.copy(), temperatures.copy()
    source_heat = 0.0
    rows, columns, values = [], [], []
    edges = []
    forcing, source_g, source_gt = np.zeros(count), np.zeros(count), np.zeros(count)

    def edge(i, j, conductance):
        if conductance == 0:
            return
        _positive(conductance, "interface conductance")
        watts = conductance * (temperatures[j] - temperatures[i])
        net[i] += watts
        net[j] -= watts
        diagonal[i] += conductance
        diagonal[j] += conductance
        if operator:
            edges.append((i, j, conductance))
            rows.extend((i, j))
            columns.extend((j, i))
            values.extend((-conductance, -conductance))
        lower[i], upper[i] = min(lower[i], temperatures[j]), max(upper[i], temperatures[j])
        lower[j], upper[j] = min(lower[j], temperatures[i]), max(upper[j], temperatures[i])

    for i, cell in enumerate(cells):
        if cell.radial_resistances is not None:
            conductance = 1 / cell.radial_resistances[0]
            room = cell.link.temperature_infinity
            radial_out[i] = conductance * (temperatures[i] - room)
            net[i] -= radial_out[i]
            diagonal[i] += conductance
            forcing[i] += conductance * room
            lower[i], upper[i] = min(lower[i], room), max(upper[i], room)
    for i, j, _ in interiors:
        conductance = 0.0
        if options.axial_conduction and options.internal_axial_conduction:
            conductance = 1 / (1 / cells[i].half_conductance + 1 / cells[j].half_conductance)
        if options.axial_convection and options.internal_axial_convection:
            conductance += _convective_conductance(
                ctx, cells[i], cells[j], None, components, options
            )
        edge(i, j, conductance)
    groups = ctx._buoyancy.groups
    for component, indices in ports.items():
        if component in boundaries:
            if not options.source_boundary_axial_conduction:
                continue
            temperature = boundaries[component]
            for i, _ in indices:
                conductance = cells[i].half_conductance if options.axial_conduction else 0.0
                watts = conductance * (temperature - temperatures[i])
                net[i] += watts
                source_heat += watts
                diagonal[i] += conductance
                forcing[i] += conductance * temperature
                source_g[i] += conductance
                source_gt[i] += conductance * temperature
                lower[i], upper[i] = min(lower[i], temperature), max(upper[i], temperature)
            continue
        total = sum(cells[i].half_conductance for i, _ in indices)
        for (i, u), (j, v) in combinations(indices, 2):
            # Eliminate one massless conduction junction: Tj = sum(Gi Ti)/sum(Gi).
            conductance = (
                cells[i].half_conductance * cells[j].half_conductance / total if total else 0.0
            )
            if options.axial_convection and (not groups or groups.get(u) == groups.get(v)):
                conductance += _convective_conductance(
                    ctx, cells[i], cells[j], component, components, options
                )
            edge(i, j, conductance)
    result = (net, diagonal, radial_out, lower, upper, source_heat)
    if operator:
        indices = list(range(count))
        matrix = csr_matrix(
            (values + list(diagonal), (rows + indices, columns + indices)),
            shape=(count, count),
        )
        return result + (matrix, forcing, source_g, source_gt, edges, net.copy())
    return result


def _implicit_trial(cells, capacities, temperatures, mutable, step, operator):
    matrix, forcing, source_g, source_gt, edges, initial_net = operator
    trial = temperatures.copy()
    if mutable.any():
        block = matrix[mutable][:, mutable]
        lhs = diags(capacities[mutable]) + step * block
        # Solve for increments. This preserves a constant temperature field even
        # for a tiny cell with an enormous conductance, avoiding cancellation of
        # two large absolute-temperature terms on the right-hand side.
        increment = spsolve(lhs.tocsc(), step * initial_net[mutable])
        trial[mutable] += increment
    radial = np.array(
        [
            (
                (trial[i] - cell.link.temperature_infinity) / cell.radial_resistances[0]
                if cell.radial_resistances is not None
                else 0.0
            )
            for i, cell in enumerate(cells)
        ]
    )
    source = float(np.sum(source_gt - source_g * trial))
    net = -radial + source_gt - source_g * trial
    # Evaluate every interface once with temperature differences. Sparse L @ T
    # subtracts large terms for nearly equal thin cells and loses conservation.
    for i, j, conductance in edges:
        watts = conductance * (trial[j] - trial[i])
        net[i] += watts
        net[j] -= watts
    return trial, net, radial, source


def _element_change(cells, capacities, old, trial):
    changes, weights = {}, {}
    for i, cell in enumerate(cells):
        if cell.link.thermal_kind == "heater":
            continue
        name = cell.link.name
        changes[name] = changes.get(name, 0.0) + capacities[i] * abs(trial[i] - old[i])
        weights[name] = weights.get(name, 0.0) + capacities[i]
    return max((changes[name] / weights[name] for name in weights), default=0.0)


# ==========================================================================
# Separate stationary walls and moving water parcels
# ==========================================================================


@dataclass
class _ThermalSection:
    """One fixed part of a pipe. Material and hydraulic data belong to its parent."""

    pipe: object
    start_node_name: object
    end_node_name: object
    high_node: list
    length: float
    volume: float
    temperature: float
    pipe_wall_temperature: float
    packages: list
    _entry_sections = None

    @property
    def start_node_packages(self):
        return self.start_node_name

    def __getattr__(self, field):
        return getattr(object.__getattribute__(self, "pipe"), field)


def _entry_packages(pipe):
    """Partition the current water at a fixed volume in INP order.

    Only a parcel straddling the cut needs a copy. Both parts inherit age
    and exposure history. The wall stays in place if transport reverses.
    """
    parcels = _physical_packages(pipe)
    remaining = pipe._entry_sections[0].volume
    # Allow for round-off when a moving front lands on the boundary.
    tol = 32 * np.spacing(pipe.volume)
    for i, p in enumerate(parcels):
        after = remaining - p["volume"]
        if abs(after) <= tol and i + 1 < len(parcels):
            return parcels[:i+1], parcels[i+1:]
        if after < 0:
            left = dict(p, volume=remaining)
            right = dict(p, volume=-after)
            return parcels[:i] + [left], [right] + parcels[i+1:]
        remaining = after
    raise RuntimeError(f"{pipe.name}: insufficient water to locate the fixed entrance.")


def _store_section_packages(pipe, first, second):
    """Restore flow order after partitioning water in fixed geometric order."""
    parcels = first + second
    if pipe.start_node_packages != pipe.start_node_name:
        parcels.reverse()
    pipe.packages = parcels


def _combine_sections(pipe, first, second):
    """Report link means, retaining the individual parcels and stationary walls."""
    _store_section_packages(pipe, first.packages, second.packages)
    for field in ("temperature", "temperature_s_in", "temperature_s_ex_air",
                  "pipe_wall_temperature"):
        value = first.volume * getattr(first, field) + second.volume * getattr(second, field)
        setattr(pipe, field, value / pipe.volume)


def entry_temperatures(pipe):
    """Save the two water means and stationary walls for a design restart."""
    sections = getattr(pipe, "_entry_sections", None)
    result = dict(
        initial_entry_fraction=None,
        initial_entry_T_C=None,
        initial_entry_wall_T_C=None,
        initial_remainder_T_C=None,
        initial_remainder_wall_T_C=None,
    )
    if sections:
        if pipe.entry_upper_node == pipe.end_node_name:
            sections = sections[::-1]
        entry, remainder = sections
        result.update(
            initial_entry_fraction=entry.volume / pipe.volume,
            initial_entry_T_C=entry.temperature,
            initial_entry_wall_T_C=entry.pipe_wall_temperature,
            initial_remainder_T_C=remainder.temperature,
            initial_remainder_wall_T_C=remainder.pipe_wall_temperature,
        )
    return result


def _initialise_entry(pipe, upper, fraction, row):
    """Create only thermal storage, without introducing a hydraulic node."""
    pipe.entry_volume = fraction * pipe.volume
    pipe.entry_upper_node = upper
    if not 0 < fraction < 1:
        return
    start, end = pipe.start_node_name, pipe.end_node_name
    joint = ("entry", pipe.name)
    remaining = pipe.volume - pipe.entry_volume
    eligible = pipe.length * fraction
    sections = []
    for is_entry in (True, False):
        prefix = "entry" if is_entry else "remainder"
        volume = pipe.entry_volume if is_entry else remaining
        length = eligible if is_entry else pipe.length - eligible
        if is_entry == (upper == start):
            a, b = start, joint
        else:
            a, b = joint, end
        water = pipe.temperature
        wall = pipe.pipe_wall_temperature
        if "initial_entry_fraction" in row and np.isfinite(row["initial_entry_fraction"]):
            if abs(row["initial_entry_fraction"] - fraction) > 1e-10:
                raise ValueError(f"{pipe.name}: the entrance has moved since the snapshot.")
            water = float(row[f"initial_{prefix}_T_C"])
            wall = float(row[f"initial_{prefix}_wall_T_C"])
        part = _ThermalSection(
            pipe, a, b, [None if is_entry else joint], length, volume,
            water, wall, [make_package(volume, water, pipe.name)],
        )
        part.temperature_s_in = part.temperature_s_ex_air = water
        sections.append(part)
    if upper != start:
        sections.reverse()
    pipe._entry_sections = tuple(sections)
    _combine_sections(pipe, *sections)


def _wall_geometry(ctx):
    """Collect link geometry and fixed junction connectivity once per initialisation."""
    links, split = [], []
    components = dict(getattr(ctx, "_thermal_components", None) or _components(ctx.wn))
    for _, pipe in ctx.wn.pipes():
        if pipe.thermal_kind not in {"heater", "pipe"}:
            continue
        if pipe._entry_sections:
            split.append((len(links), pipe))
            first, second = pipe._entry_sections
            components[first.end_node_name] = first.end_node_name
            links.extend((first, second))
        else:
            links.append(pipe)
    boundaries = _boundary_temperatures(ctx, components)
    ports = {}
    for k, p in enumerate(links):
        for end, node in enumerate((p.start_node_name, p.end_node_name)):
            comp = components[node]
            level = p.thermal_kind == "heater" or p.high_node[0] is None
            upper = not level and any(components[h] == comp for h in p.high_node)
            # An upper port may supply warm water, a lower port cold water.
            ports.setdefault(comp, []).append((2 * k + end, level or upper, not upper))
    junction, pairs, sources, port_nodes = [], [], [], []
    # Pipe ends are fixed even when transport changes the number of parcels.
    # Record only the pairs for which FCV or CV closure could interrupt buoyancy.
    sides = ctx._buoyancy.sides
    valve_pairs = []

    def endpoint(port):
        p = links[port // 2]
        node = p.end_node_name if port % 2 else p.start_node_name
        return ctx._buoyancy.port(p, node)

    for comp, items in ports.items():
        if comp in boundaries:
            sources.extend((idx, boundaries[comp]) for idx, _, _ in items)
            continue
        if len(items) < 2:
            continue
        start = len(port_nodes)
        port_nodes.extend(x[0] for x in items)
        junction.extend([start] * len(items))
        for (a, (_, ha, ca)), (b, (_, hb, cb)) in combinations(enumerate(items), 2):
            if sides:
                u, v = endpoint(items[a][0]), endpoint(items[b][0])
                if sides.get(u) != sides.get(v):
                    valve_pairs.append((len(pairs), u, v))
            pairs.append((a + start, b + start, ha and cb, ca and hb))

    def array(field):
        return np.asarray([getattr(p, field) for p in links], float)

    diameter = array("diameter")
    metal = np.pi * array("e_link") * (diameter + array("e_link"))
    heater = np.array([p.thermal_kind == "heater" for p in links], bool)
    wall_links = np.flatnonzero((metal > 0) & ~heater)
    wall_index = np.full(len(links), -1, int)
    wall_index[wall_links] = np.arange(len(wall_links))
    angle = array("theta")
    material = np.array([p.mat_pipe for p in links])
    # Geometry of each stationary outer surface, independent of parcel motion.
    insulation = np.where(array("insulator").astype(bool), array("e_insulator"), 0.0)
    outside = diameter + 2 * (array("e_link") + insulation)
    horizontal = angle[wall_links] < np.pi / 6
    return dict(
        exterior_geometry=(
            np.where(horizontal, ctx.gravity, ctx.gravity * np.sin(angle[wall_links])),
            horizontal, array("wall")[wall_links].astype(bool), outside[wall_links],
            array("length")[wall_links],
        ),
        links=links,
        split=split,
        diameter=diameter,
        area=np.pi * diameter**2 / 4,
        metal=metal,
        length=array("length"),
        heater=heater,
        wall_links=wall_links,
        wall_index=wall_index,
        products=[
            (key, np.flatnonzero((material == key) & (metal > 0))) for key in sorted(set(material))
        ],
        gravity_scale=np.where((angle < np.pi / 6) | heater, 1.0, np.sin(angle)),
        room=array("temperature_infinity"),
        level=np.array([p.high_node[0] is None for p in links]),
        rising=np.array([p.end_node_name in p.high_node for p in links]),
        port_nodes=np.asarray(port_nodes, int),
        valve_pairs=valve_pairs,
        water_groups=None,
        blocked_pairs=np.empty(0, dtype=int),
        junction=np.asarray(junction, int),
        pairs=np.asarray(pairs, int).reshape(-1, 4).T,
        source_ports=np.asarray([x for x, _ in sources], int),
        source_values=np.asarray([x for _, x in sources], float),
    )


def _wall_interfaces(
    ctx, geom, options, owner, ends, inner, water_half, wall_half, temp, rho_cp, flows, rho, n
):
    """Connect incident water parcels and stationary walls at each junction.

    Each medium has its own junction temperature and no junction storage.
    Eliminating that temperature gives the conductance between branches i
    and j as G_i G_j / sum(G), with G measured from a centre to its port.
    Only the end parcel touches a port. The wall spans its fixed section.
    Buoyancy adds a water-only exchange on eligible pairs.
    """
    port = ends[geom["port_nodes"]]
    joint = geom["junction"]
    a, b, fwd, rev = geom["pairs"]
    left, right = port[a], port[b]
    pid = owner[port]
    iw = geom["wall_index"]
    hw = water_half[port].copy()
    hp = wall_half[pid].copy()
    fixed = geom["heater"][pid]
    if fixed.any():
        # A thermostatted vessel is one finite half-resistance. Allocate it
        # between the two paths by their incident conductances, only once.
        def other_sum(x):
            return np.bincount(joint, weights=x * (~fixed), minlength=len(port))[joint[fixed]]

        w, p = other_sum(hw), other_sum(hp)
        frac = np.divide(p, w + p, out=np.zeros_like(p), where=w + p > 0)
        total = hw[fixed] + hp[fixed]
        hw[fixed], hp[fixed] = total * (1 - frac), total * frac

    def star(g):
        if not len(a):
            return np.array([], float)
        s = np.bincount(joint, weights=g)[joint[a]]
        return np.divide(g[a] * g[b], s, out=np.zeros_like(s), where=s > 0)

    wall_g = star(hp)
    wall_node = np.where(fixed, port, n + iw[pid])
    keep = wall_g > 0
    wa, wb = wall_node[a[keep]], wall_node[b[keep]]
    # Parcels within a thermal section share one stationary wall.
    ia = inner
    ib = inner + 1
    internal = np.zeros(len(ia))
    if options.axial_conduction and options.internal_axial_conduction:
        internal = 1 / (1 / water_half[ia] + 1 / water_half[ib])
    x = np.concatenate((left, ia))
    y = np.concatenate((right, ib))
    water_g = np.concatenate((star(hw), internal))
    if options.axial_convection and len(x):
        d = geom["diameter"][owner]
        area = geom["area"][owner]
        g = ctx.gravity * geom["gravity_scale"][owner]
        beta = property_values(ctx.interpolators, "w_beta", temp[:n])
        nu = property_values(ctx.interpolators, "w_mu", temp[:n]) / rho
        if np.any(nu <= 0) or np.any(beta < 0):
            raise ValueError("Invalid viscosity or expansion coefficient.")
        re = flows * d / (area * nu)
        diff = temp[x] - temp[y]
        delta = np.abs(diff)
        parent = owner[ia]
        up = geom["rising"][parent]
        level = geom["level"][parent]
        forward = np.concatenate(
            (fwd.astype(bool), (level | up) & options.internal_axial_convection)
        )
        reverse = np.concatenate(
            (rev.astype(bool), (level | ~up) & options.internal_axial_convection)
        )
        diameter = np.minimum(d[x], d[y])
        allowed = np.where(diff > 0, forward, reverse)
        # Only the added water exchange is masked. Both conductive paths
        # and all internal parcel interfaces retain their conductances.
        if geom["blocked_pairs"].size:
            allowed[geom["blocked_pairs"]] = False
        stagnant = (re[x] + re[y]) == 0
        if options.axial_convection_mode == "richardson":
            scale = g * beta / nu**2
            gr = (scale[x] + scale[y]) * delta * diameter**3 / 2
            allowed &= stagnant | (gr > options.richardson_threshold * ((re[x] + re[y]) / 2) ** 2)
        else:
            allowed &= stagnant
        speed = g * beta / nu
        vel = ctx.factor * np.minimum(speed[x], speed[y]) * diameter**2 * delta
        water_g += np.where(
            allowed, vel * np.minimum(area[x], area[y]) * (rho_cp[x] + rho_cp[y]) / 4, 0.0
        )
    return np.r_[x, wa], np.r_[y, wb], np.r_[water_g, wall_g[keep]]


def _contact_start_weight(z):
    """Weight the initial water–wall temperature difference over one heat step.

    For an isolated contact, the temperature difference decays by exp(-z).
    The average difference is a times the initial difference plus (1-a)
    times the final one, with a = 1/z - 1/expm1(z). Use the limiting
    series near zero and avoid overflow for very rapid heat exchange.
    """
    small = z < 1e-4
    weight = np.empty_like(z)
    weight[small] = 0.5 - z[small] / 12
    other = z[~small]
    weight[~small] = 1 / other - 1 / np.expm1(np.minimum(other, 700.0))
    return weight


def _mean_wall_temperature(wall, excursion, z):
    """Predict the mean wall temperature for the exterior film iteration.

    The mean of 1 - exp(-rate * t) over the trial interval is
    1 + expm1(-z)/z. Use its limiting series for small z.
    """
    rise = np.where(z < 1e-4, z * (0.5 - z / 6), 1 + np.expm1(-z) / z)
    return wall + excursion * rise


def _wall_solve_step(
    u, cap, free, i, j, g, external, bath, ext_g, groups, dt, opt, *, contact_count,
    exterior_data=None,
):
    """Solve the coupled energy balance for one accepted heat step.

    The last contact_count edges connect each water parcel to its stationary
    wall section. These edges and the wall-to-room paths use exponential
    time weights. Axial paths still use the end temperatures.
    """
    size = len(u)

    def add(k, w):
        return np.bincount(k, weights=w, minlength=size)

    if (
        not np.isfinite(cap).all()
        or np.any(cap <= 0)
        or np.any(g < 0)
        or np.any(ext_g < 0)
        or not np.isfinite(g).all()
        or not np.isfinite(ext_g).all()
    ):
        raise ValueError("Invalid heat capacity or conductance in the pipe-wall balance.")
    paths = add(i, g) + add(j, g)
    fraction = None
    if contact_count:
        contacts = slice(-contact_count, None)
        water, wall, film = i[contacts], j[contacts], g[contacts]
        # A parcel responds to its own contact. The shared wall responds
        # to the sum of all contacts on that section. This rate is exact
        # for an isolated pair and approximate when other paths interact.
        total_film = add(wall, film)
        total_water = add(wall, cap[water])
        rate = film / cap[water] + total_film[wall] / cap[wall]
    q = g * (u[j] - u[i])
    interior = add(i, q) - add(j, q)
    difference = bath - u[external]
    if exterior_data is not None:
        interpolators, geometry, solid = exterior_data
        # The first exterior entries are the stationary walls. At this point
        # ext_g holds only zero-thickness paths and fixed source connections.
        walls = slice(0, len(solid))
        nodes = external[walls]
        # Include the initial axial power at each wall. A pipe at room
        # temperature can start warming through a neighbouring pipe alone.
        power = interior[nodes] + add(external, ext_g * difference)[nodes]
        degree = paths[nodes] + add(external, ext_g)[nodes]
        wall_rate = total_film[nodes] / total_water[nodes] + degree / cap[nodes]
        excursion = power / (cap[nodes] * wall_rate)
        # At zero driving difference the inclined-cylinder correlation
        # has zero heat flux but no finite limiting conductance.
        _, horizontal, surrounded, _, _ = geometry
        inclined = ~horizontal & ~surrounded
    if opt.implicit_step_control == "equilibrium_scaled":
        same = free[i] & free[j]
        w = cap[i] / (cap[i] + cap[j])
        if contact_count:
            # The step allowance should stay the same when identical water
            # is subdivided. Keep each parcel's own capacity in the balance.
            w[contacts] = total_water[wall] / (total_water[wall] + cap[wall])
        partial = add(i, q * np.where(same, 1 - w, 1)) - add(j, q * np.where(same, w, 1))
        floor = opt.max_temperature_change_K * np.bincount(groups, weights=cap)
    active = free[i] & free[j] & (g > 0)
    a, b = i[active], j[active]
    idx = np.arange(size)
    rows, cols = np.r_[idx, a, b], np.r_[idx, b, a]
    retries = 0
    correction = None
    while True:
        # Re-evaluate the exterior for the actual trial duration. Only
        # the prediction combines contacts into one effective water store.
        ext_implicit = ext_g
        if exterior_data is not None:
            z = dt * wall_rate
            predicted = (
                _mean_wall_temperature(u[nodes], excursion, z)
                if correction is None else correction
            )
            conductance, fraction = wall_exterior(
                interpolators, predicted, bath[walls], solid, geometry,
            )
            if not np.isfinite(conductance).all() or np.any(conductance < 0):
                raise ValueError("Invalid exterior conductance in the pipe-wall balance.")
            ext_g[walls] = conductance
            ext_implicit = ext_g.copy()
            weight = 1 - _contact_start_weight(z)
            ext_implicit[walls] *= weight
        qenv = add(external, ext_g * difference)
        rhs = (interior + qenv) * free
        diagonal = paths + add(external, ext_g)
        if opt.implicit_step_control == "equilibrium_scaled":
            target = np.divide(partial + qenv, diagonal, out=np.zeros_like(u), where=diagonal > 0)
            scale = np.maximum(np.bincount(groups, weights=cap * abs(target)), floor)
        # The right-hand side already contains the full initial heat rate.
        # Weight only the increments, recalculating after a rejected step.
        implicit = g
        if contact_count:
            implicit = g.copy()
            implicit[contacts] *= 1 - _contact_start_weight(dt * rate)
            diagonal = add(i, implicit) + add(j, implicit) + add(external, ext_implicit)
        off = -implicit[active]
        entries = np.r_[diagonal, off, off] * dt
        entries[:size] += cap
        inc = spsolve(csr_matrix((entries, (rows, cols)), shape=(size, size)), dt * rhs)
        if not np.isfinite(inc).all():
            raise ArithmeticError("Non-finite pipe-wall solution.")
        if opt.implicit_step_control == "equilibrium_scaled":
            change = np.bincount(groups, weights=cap * abs(inc))
            ratio = np.max(np.divide(change, scale, out=np.zeros_like(scale), where=scale > 0))
        else:
            ratio = np.max(abs(inc)) / opt.max_temperature_change_K
        if ratio <= 1 + 1e-12:
            if exterior_data is not None and correction is None:
                # Heat can reach an initially uniform pipe through more than
                # one neighbour. Resolve an ambiguous air film once, using
                # the trial mean. No time, energy or transport is advanced.
                near_room = inclined & (abs(predicted - bath[walls]) <= opt.bound_tolerance_K)
                if near_room.any():
                    trial = u[nodes] + weight * inc[nodes]
                    refine = near_room & (abs(trial - bath[walls]) > opt.bound_tolerance_K)
                    if refine.any():
                        correction = np.where(refine, trial, predicted)
                        continue
            break
        correction = None
        dt *= max(0.1, min(0.8, opt.stability_safety / ratio))
        retries += 1
        if dt < opt.min_substep_s:
            raise RuntimeError("Pipe-wall temperature step fell below the minimum.")
    v = u + inc
    tol = opt.bound_tolerance_K
    if (
        v.min() < min(u.min(), bath.min(initial=np.inf)) - tol
        or v.max() > max(u.max(), bath.max(initial=-np.inf)) + tol
    ):
        raise ArithmeticError("Implicit pipe-wall step escaped its thermal bounds.")
    # Incoming heat at a fixed node is compensated by its thermostat.
    watts = q + implicit * (inc[j] - inc[i])
    outer = ext_g * difference - ext_implicit * inc[external]
    heating = -(add(i, watts) - add(j, watts) + add(external, outer)) * (~free)
    stored = cap * inc
    residual = abs(stored.sum() - dt * (heating.sum() + outer.sum()))
    return dt, v, stored, heating * dt, outer * dt, residual, retries, fraction


def _advance_separate_wall(ctx, flows, dt_s, opt):
    """Couple parcel temperatures to one fixed wall store per thermal section.

    The wall radius bisects the log resistance. The water film and inner
    half lead to this store. Only the outer half, insulation, surroundings
    and external film contribute to the remaining resistance to ambient.
    Axial water and material conduction use their own cross-sections.
    """
    geom = getattr(ctx, "_wall_geometry", None)
    if geom is None:
        geom = ctx._wall_geometry = _wall_geometry(ctx)
    groups = ctx._buoyancy.groups
    if geom["water_groups"] is not groups:
        geom["blocked_pairs"] = np.asarray(
            [k for k, u, v in geom["valve_pairs"] if groups and groups[u] != groups[v]],
            dtype=int,
        )
        geom["water_groups"] = groups
    links = geom["links"]
    m = len(links)
    if not m:
        return HeatStepSummary(dt_s, 0, 0, dt_s, {}, {}, {}, 0.0, 0.0)
    for k, parent in geom["split"]:
        links[k].packages, links[k + 1].packages = _entry_packages(parent)
    counts = np.asarray([len(p.packages) for p in links])
    if counts.min() <= 0:
        raise ValueError("A physical pipe needs at least one water parcel.")
    end = np.cumsum(counts) - 1
    first = end + 1 - counts
    ends = np.column_stack((first, end)).ravel()
    parcels = [v for p in links for v in _physical_packages(p)]
    n = len(parcels)
    owner = np.repeat(np.arange(m), counts)
    wl = geom["wall_links"]
    wi = geom["wall_index"]
    heater = geom["heater"]
    material_nodes = np.arange(n, n + len(wl))
    group = np.r_[owner, wl]
    # A wall and its water have separate timestep controls.
    controls = np.r_[owner, m + np.arange(len(wl))]
    # Keep the equilibrium test on each original pipe. Each contribution
    # enters as capacity times absolute change, separately for water and wall.
    for k, _ in geom["split"]:
        controls[first[k+1]:end[k+1]+1] = k
        if wi[k] >= 0:
            controls[n + wi[k+1]] = m + wi[k]
    free = ~heater[group]
    idx = np.flatnonzero(free[:n])
    connected = wi[owner[idx]] >= 0
    contact = idx[connected]
    wall_node = n + wi[owner[contact]]
    section = wall_node - n
    bare = idx[~connected]
    env_node = np.r_[material_nodes, bare]
    env_link = np.r_[wl, owner[bare]]
    room = geom["room"][env_link]
    ordinary_links = [links[owner[k]] for k in idx]
    ordinary_water = [parcels[k] for k in idx]
    flow = np.asarray([abs(flows.get(p.name, 0)) for p in links])[owner]
    inner = np.flatnonzero(owner[1:] == owner[:-1])
    source = (
        ends[geom["source_ports"]] if opt.source_boundary_axial_conduction else np.array([], int)
    )
    source_w = source[wi[owner[source]] >= 0]
    source_nodes = np.r_[source, n + wi[owner[source_w]]]
    src_values = geom["source_values"][: len(source)]
    bath = np.r_[room, src_values, src_values[wi[owner[source]] >= 0]]
    external = np.r_[env_node, source_nodes]
    vol = np.asarray([p["volume"] for p in parcels], float)
    length = vol / geom["area"][owner]
    u = np.asarray(
        [p["temperature"] for p in parcels]
        + [getattr(links[k], "pipe_wall_temperature", links[k].temperature) for k in wl],
        float,
    )
    for k in np.flatnonzero(heater):
        u[first[k] : end[k] + 1] = links[k].heater_temperature
    if not np.isfinite(u).all() or not np.isfinite(vol).all() or np.any(vol <= 0):
        raise ValueError("Invalid initial water or wall temperature or parcel volume.")
    net = np.zeros(m)
    loss = np.zeros(m)
    thermostat = np.zeros(m)
    accepted = rejected = 0
    elapsed = boundary = residual = 0.0
    shortest = dt_s

    def prop(name, values):
        return property_values(ctx.interpolators, name, values)

    def aggregate(values):
        return np.bincount(group, weights=values, minlength=m)

    while elapsed < dt_s:
        if accepted >= opt.max_substeps:
            raise RuntimeError("Separate-wall heat exchange exceeded its substep limit.")
        t = u[:n]
        rho = prop("w_rho", t)
        rhoc = rho * prop("w_cp", t)
        cap = np.zeros(len(u))
        cap[:n] = rhoc * vol
        material_temp = t[first].copy()
        material_temp[wl] = u[n:]
        hw = np.zeros(n)
        hp = np.zeros(m)
        if opt.axial_conduction:
            hw = 2 * prop("w_k", t) * geom["area"][owner] / length
        for key, ids in geom["products"]:
            if not len(ids):
                continue
            k = ids[~heater[ids]]
            tw = material_temp[k]
            if len(k):
                cap[n + wi[k]] = (
                    prop(key + "_rho", tw)
                    * prop(key + "_cp", tw)
                    * geom["metal"][k]
                    * geom["length"][k]
                )
            if opt.axial_conduction:
                hp[ids] = (
                    2
                    * prop(key + "_k", material_temp[ids])
                    * geom["metal"][ids]
                    / geom["length"][ids]
                )
        i, j, g = _wall_interfaces(
            ctx, geom, opt, owner, ends, inner, hw, hp, u, rhoc, flow, rho, n
        )
        # A closed outer boundary still permits water-wall exchange.
        exterior = np.zeros(len(env_node))
        film = np.zeros(len(contact))
        exterior_data = None
        if len(idx) and (opt.radial or len(contact)):
            r = _radial_array(
                ordinary_links, ordinary_water, flow[idx], ctx.interpolators, ctx.gravity,
                material_temp[owner[idx]], defer_air=not len(bare),
            )
            half = r[connected, 2] / 2
            conductance = 1 / (r[connected, 1] + half)
            film = r[connected, 1] * conductance
            i, j = np.r_[i, contact], np.r_[j, wall_node]
            g = np.r_[g, conductance]
            if opt.radial and len(wl):
                # The parallel parcel areas make up one fixed exterior.
                path = half + r[connected, 3] + r[connected, 4]
                solid = 1 / np.bincount(section, weights=1 / path)
                exterior_data = (ctx.interpolators, geom["exterior_geometry"], solid)
            if opt.radial and len(bare):
                exterior[len(wl):] = 1 / r[~connected, 0]
        source_half = hw[source] + hp[owner[source]] * heater[owner[source]]
        ext_g = np.r_[exterior, source_half, hp[owner[source_w]]]
        step, v, stored, added, ambient, err, retries, fraction = _wall_solve_step(
            u, cap, free, i, j, g, external, bath, ext_g, controls, dt_s - elapsed, opt,
            contact_count=len(contact), exterior_data=exterior_data,
        )
        elapsed += step
        accepted += 1
        rejected += retries
        shortest = min(shortest, step)
        residual = max(residual, err)
        net += aggregate(stored)
        thermostat += aggregate(added)
        loss -= np.bincount(env_link, weights=ambient[:len(env_node)], minlength=m)
        boundary += float(ambient[len(env_node):].sum())
        inside = v[:n].copy()
        outside = inside.copy()
        inside[contact] -= film * (v[contact] - v[wall_node])
        if opt.radial:
            if len(wl):
                # Report end temperatures using the shared exterior resistance.
                surface = room[:len(wl)] + fraction * (v[n:] - room[:len(wl)])
                outside[contact] = surface[section]
            if len(bare):
                rate = (v[bare] - room[len(wl):]) * exterior[len(wl):]
                inside[bare] -= r[~connected, 1] * rate
                outside[bare] = room[len(wl):] + r[~connected, 5] * rate
        else:
            outside[contact] = v[wall_node]
        for k, p in enumerate(parcels):
            p["old_temperature"] = float(t[k])
            p["temperature"] = float(v[k])
            p["temperature_s_in"] = float(inside[k])
            p["temperature_s_ex_air"] = float(outside[k])
        u = v
        for k, p in enumerate(links):
            p.pipe_wall_temperature = float(u[n + wi[k]] if wi[k] >= 0 else u[first[k]])
            if counts[k] == 1:
                s = parcels[first[k]]
                p.temperature = s["temperature"]
                p.temperature_s_in = s["temperature_s_in"]
                p.temperature_s_ex_air = s["temperature_s_ex_air"]
            else:
                sub = slice(first[k], end[k] + 1)
                w = vol[sub] / p.volume
                p.temperature = float(w @ u[sub])
                p.temperature_s_in = float(w @ inside[sub])
                p.temperature_s_ex_air = float(w @ outside[sub])

    for _, parent in geom["split"]:
        _combine_sections(parent, *parent._entry_sections)

    def by_link(vector):
        result = {p.name: float(v) for p, v in zip(links, vector)}
        for k, parent in geom["split"]:
            result[parent.name] = float(vector[k] + vector[k + 1])
        return result

    return HeatStepSummary(
        dt_s,
        accepted,
        rejected,
        shortest,
        by_link(net),
        by_link(loss),
        {links[k].name: float(thermostat[k]) for k in np.flatnonzero(heater)},
        boundary,
        float(residual),
    )


def advance_heat_exchange(ctx, flows_m3_s, dt_s, *, options=None, link_status=None):
    """Advance heat exchange only; retain no substep time/temperature histories.

    Properties are frozen within each accepted substep. Interface energy is added
    and removed once, with equal magnitude. The reported balance uses these same
    substep heat capacities; temperature-dependent properties are recomputed on
    the next substep. HWH parcels are thermostatted, with compensation accounted
    separately from radial losses and stored-energy change.

    Supply the current hydraulic link_status mapping for networks with
    FCVs or check valves. Only reported closures suppress buoyancy.
    Omitting status keeps the original connected-junction assumption for this call.
    """
    options = options or ctx.thermal_options
    if ctx.thermal_options.buoyancy_entry_zone_mode == "volume" and not options.separate_pipe_wall:
        raise ValueError("Reinitialise the thermal model before disabling separate walls.")
    if not np.isfinite(dt_s) or dt_s < 0:
        raise ValueError("dt_s must be finite and nonnegative.")
    if not np.isfinite(ctx.factor) or ctx.factor < 0:
        raise ValueError("The axial convection factor must be finite and nonnegative.")
    flows = {name: float(value) for name, value in flows_m3_s.items()}
    if not all(np.isfinite(value) for value in flows.values()):
        raise ValueError("Hydraulic flows must be finite SI values.")
    if options.axial_convection and dt_s > 0:
        ctx._buoyancy.update(link_status)
    if options.separate_pipe_wall and dt_s > 0:
        return _advance_separate_wall(ctx, flows, float(dt_s), options)
    names = [name for name, link in ctx.wn.pipes() if link.thermal_kind in {"pipe", "heater"}]
    net_total = dict.fromkeys(names, 0.0)
    radial_total = dict.fromkeys(names, 0.0)
    heater_total = {name: 0.0 for name in names if ctx.wn.get_link(name).thermal_kind == "heater"}
    elapsed, accepted, rejected, smallest, balance, source_total = (
        0.0,
        0,
        0,
        float(dt_s),
        0.0,
        0.0,
    )
    while elapsed < dt_s:
        if accepted >= options.max_substeps:
            raise RuntimeError(
                "Thermal substep limit reached; the outer interval was not completed."
            )
        cells, ports, interiors, components, boundaries = _snapshot(ctx, flows, options)
        if not cells:
            elapsed = float(dt_s)
            break
        implicit = options.integration_method == "implicit"
        data = _rates(
            ctx,
            cells,
            ports,
            interiors,
            components,
            boundaries,
            options,
            operator=implicit,
        )
        net, diagonal, radial_out, lower, upper, source_watts = data[:6]
        temperatures = np.array([cell.temperature for cell in cells])
        capacities = np.array([cell.capacity for cell in cells])
        mutable = np.array([cell.link.thermal_kind != "heater" for cell in cells])
        rates = np.where(mutable, net / capacities, 0.0)
        remaining = dt_s - elapsed
        step = remaining
        control_limit = options.max_temperature_change_K
        equilibrium_allowances = None
        if implicit and options.implicit_step_control == "equilibrium_scaled":
            equilibrium_allowances = equilibrium_link_allowances(
                cells, capacities, temperatures, data[6:], options.max_temperature_change_K
            )
            control_limit = 1.0
        maximum_rate = float(np.max(np.abs(rates)))
        if maximum_rate > 1e-15 and not implicit:
            active = mutable & (diagonal > 0)
            if active.any():
                step = min(
                    step,
                    options.stability_safety * float(np.min(capacities[active] / diagonal[active])),
                )
            step = min(step, options.max_temperature_change_K / maximum_rate)
        while True:
            if not np.isfinite(step) or step <= 0 or elapsed + step <= elapsed:
                raise RuntimeError(
                    "Thermal substep cannot advance time; no temperature clipping was applied."
                )
            if step < options.min_substep_s and remaining > options.min_substep_s:
                raise RuntimeError(
                    "Thermal substep fell below min_substep_s; no temperature clipping was applied."
                )
            if implicit:
                trial, net, radial_out, source_watts = _implicit_trial(
                    cells, capacities, temperatures, mutable, step, data[6:]
                )
                change = (
                    scaled_element_change(
                        cells, capacities, temperatures, trial, equilibrium_allowances
                    )
                    if equilibrium_allowances is not None
                    else _element_change(cells, capacities, temperatures, trial)
                )
                if change > control_limit * (1 + 1e-12):
                    step *= max(0.1, min(0.8, 0.8 * control_limit / change))
                    rejected += 1
                    continue
                # An implicit step can carry heat across several interfaces.
                # Its positive conductance matrix preserves system-wide bounds.
                lower, upper = np.full(len(cells), min(lower)), np.full(len(cells), max(upper))
            else:
                trial = temperatures + rates * step
            if (
                np.isfinite(trial).all()
                and np.all(trial >= lower - options.bound_tolerance_K)
                and np.all(trial <= upper + options.bound_tolerance_K)
            ):
                break
            step /= 2
            rejected += 1
        stored = float(np.sum(capacities[mutable] * (trial[mutable] - temperatures[mutable])))
        heater = -float(np.sum(net[~mutable])) * step
        radial = float(np.sum(radial_out)) * step
        boundary = source_watts * step
        balance = max(balance, abs(stored + radial - heater - boundary))
        for i, cell in enumerate(cells):
            package, link = cell.package, cell.link
            package["temperature"] = float(trial[i])
            if cell.radial_resistances is not None:
                resistance, r_water, _, _, _, r_air = cell.radial_resistances
                watts = (trial[i] - link.temperature_infinity) / resistance
                package["temperature_s_in"] = float(trial[i] - watts * r_water)
                package["temperature_s_ex_air"] = float(link.temperature_infinity + watts * r_air)
            elif link.thermal_kind == "heater":
                package["temperature_s_in"] = package["temperature_s_ex_air"] = (
                    link.heater_temperature
                )
            else:
                package["temperature_s_in"] = package["temperature_s_ex_air"] = float(trial[i])
            net_total[link.name] += float(net[i] * step) if mutable[i] else 0.0
            radial_total[link.name] += float(radial_out[i] * step)
            if not mutable[i]:
                heater_total[link.name] -= float(net[i] * step)
        source_total += boundary
        accepted += 1
        smallest = min(smallest, step)
        elapsed = float(dt_s) if step == remaining else elapsed + step
    for name in names:
        link = ctx.wn.get_link(name)
        for field, attribute in (
            ("temperature", "temperature"),
            ("temperature_s_in", "temperature_s_in"),
            ("temperature_s_ex_air", "temperature_s_ex_air"),
        ):
            setattr(
                link,
                attribute,
                sum(p["volume"] * p[field] for p in link.packages) / link.volume,
            )
    return HeatStepSummary(
        float(dt_s),
        accepted,
        rejected,
        smallest,
        net_total,
        radial_total,
        heater_total,
        source_total,
        balance,
    )


# ==========================================================================
# Thermal state and integration with prescribed flows
# ==========================================================================


@dataclass
class SimulationContext:
    """
    Shared simulation dependencies and settings used across the thermal model.

    Parameters
    ----------
    wn : object
        WNTR network model.
    pipes_df : object
        Pipe-property table.
    duration : int
        Total simulation duration [s].
    time_step : int
        Simulation time step [s].
    interpolators : dict
        Interpolation functions for temperature-dependent properties.
    factor : float
        Model factor used in thermal calculations.
    q_dics : dict
        Heat-tracking dictionary.
    source_temperature : float
        Explicit reservoir boundary temperature [°C], not a TMV mixing reference.
    gravity : float
        Gravitational acceleration [m/s²].
    thermal_options : ThermalOptions
        Heat-exchange timestep limits, physics switches and parcel-merge tolerance.
    """

    wn: object
    pipes_df: object
    duration: int
    time_step: int
    interpolators: dict
    factor: float
    q_dics: dict
    source_temperature: float
    gravity: float = 9.81
    thermal_options: ThermalOptions = data_field(default_factory=ThermalOptions)


def get_network_data(wn, *, map_units_per_metre=1, include_virtual_boundary=True):
    """
    Extract node and link metadata from a WNTR network.

    Parameters
    ----------
    wn : wntr.network.WaterNetworkModel
        WNTR network model containing nodes and links.
    map_units_per_metre : float
        Drawing units per metre for the plan coordinates and pipe vertices.
    include_virtual_boundary : bool
        Show the hydraulic boundary connectors and their source symbols.

    Returns
    -------
    dict
        Dictionary containing serialised network metadata.

    Notes
    -----
    Metadata is collected directly from the network objects into plain dictionaries.
    """
    if not np.isfinite(map_units_per_metre) or map_units_per_metre <= 0:
        raise ValueError("map_units_per_metre must be finite and positive.")
    hidden_links = set()
    hidden_nodes = set()
    # A virtual source supplies head at the physical inlet. Draw the
    # symbol at the inlet elevation, independently of the imposed head.
    boundary_elevations = {}
    for name, link in wn.pipes():
        if getattr(link, "thermal_kind", None) == "boundary":
            boundary_elevations[link.start_node_name] = link.end_node.elevation
            if not include_virtual_boundary:
                hidden_links.add(name)
                if len(wn.get_links_for_node(link.start_node_name)) == 1:
                    hidden_nodes.add(link.start_node_name)
    nodes = []
    for name, node in wn.nodes():
        if name in hidden_nodes:
            continue
        node_data = {
            "name": name,
            "coordinates": tuple(float(v) / map_units_per_metre for v in node.coordinates),
            "node_type": node.node_type,
        }

        if node.node_type == "Junction":
            node_data["elevation"] = node.elevation
            node_data["demand_timeseries_list"] = []
            for d in node.demand_timeseries_list:
                node_data["demand_timeseries_list"].append({"base_val": d.base_value})

        elif node.node_type == "Tank":
            node_data["elevation"] = node.elevation
            node_data["diameter"] = node.diameter
            node_data["max_level"] = node.max_level

        elif node.node_type == "Reservoir":
            node_data["base_head"] = node.base_head
            if name in boundary_elevations:
                node_data["elevation"] = boundary_elevations[name]

        nodes.append(node_data)

    links = []
    for name, link in wn.links():
        if name in hidden_links:
            continue
        link_data = {
            "name": name,
            "start_node_name": link.start_node_name,
            "end_node_name": link.end_node_name,
        }

        if hasattr(link, "diameter"):
            link_data["diameter"] = link.diameter

        if hasattr(link, "length"):
            link_data["length"] = link.length

        if link.vertices:
            link_data["vertices"] = [
                tuple(float(v) / map_units_per_metre for v in point)
                for point in link.vertices
            ]
        links.append(link_data)

    return {"nodes": nodes, "links": links}


def init_heat_tracking(links_iterable):
    """
    Initialise data structures for tracking heat transfer in the network.

    Parameters
    ----------
    links_iterable : iterable
        Iterable of link names to include in the heat-tracking structure.

    Returns
    -------
    dict
        Dictionary storing heat-transfer tracking variables for each included link.

    Notes
    -----
    Thermal initialisation removes nonphysical boundary/accessory records.
    """
    Q = {}
    for name in links_iterable:
        Q[name] = {
            "heat_flow": [],
            "radial_heat_transferred": [],
            "net_heat_change": [],
            "sum_net": 0.0,
            "sum_pos": 0.0,
            "sum_neg": 0.0,
        }

    return Q


def update_heat(
    heat_dic,
    link_name: str,
    heat_flow_W_radial: float,
    net_heat_change_J: float,
    dt_s: float,
) -> None:
    """
    Update heat tracking for a link.

    Parameters
    ----------
    heat_dic : dict
        Dictionary storing accumulated heat values.
    link_name : str
        Name of the link being updated.
    heat_flow_W_radial : float
        Radial heat flow for the current time step [W].
    net_heat_change_J : float
        Net heat change for the current time step [J].
    dt_s : float
        Time-step duration [s].

    Returns
    -------
    None

    Notes
    -----
    This function updates the heat tracking dictionary in place.
    If the link name is not present in the tracking dictionary, the update is skipped.
    """
    if link_name not in heat_dic:
        return

    heat_J = heat_flow_W_radial * dt_s
    rec = heat_dic[link_name]

    rec["heat_flow"].append(heat_flow_W_radial)
    rec["radial_heat_transferred"].append(heat_J)
    rec["net_heat_change"].append(net_heat_change_J)

    rec["sum_net"] += net_heat_change_J

    if heat_J >= 0:
        rec["sum_pos"] += heat_J
    else:
        rec["sum_neg"] += heat_J


def _push_packages(link, incoming, ctx):
    """Retain one pipe volume and return displaced parcels, without rounding flow.

    This is the compatibility runner's existing source-driven transport scheme.
    The coupled runner handles simultaneous flows and recirculation.
    """
    arriving = []
    for original in incoming:
        package = original.copy()
        if package["volume"] <= 0:
            continue
        if link.thermal_kind == "heater":
            temperature = package["temperature"]
            rho_cp = get_property(temperature, "w_rho", ctx.interpolators) * get_property(
                temperature, "w_cp", ctx.interpolators
            )
            link.heater_transport_heat_J += (
                package["volume"] * rho_cp * (link.heater_temperature - temperature)
            )
            package["temperature"] = link.heater_temperature
            package["temperature_s_in"] = link.heater_temperature
            package["temperature_s_ex_air"] = link.heater_temperature
        elif package["old_pipe"] != link.name:
            temperature = package["temperature"]
            room = link.temperature_infinity
            arithmetic = (temperature + room) / 2
            geometric = (temperature * room) ** 0.5
            package["temperature_s_in"] = arithmetic if temperature >= room else geometric
            package["temperature_s_ex_air"] = geometric if temperature >= room else arithmetic
        package["old_pipe"] = link.name
        package["old_temperature"] = package["temperature"]
        arriving.append(package)
    queue = arriving + [p.copy() for p in link.packages if p["volume"] > 0]
    retained, displaced, available = [], [], link.volume
    for package in queue:
        if available <= 0:
            displaced.append(package)
            continue
        keep = min(available, package["volume"])
        part = package.copy()
        part["volume"] = keep
        retained.append(part)
        available -= keep
        remainder = package["volume"] - keep
        if remainder > 0:
            part = package.copy()
            part["volume"] = remainder
            displaced.append(part)
    if available > link.volume * 1e-12:
        raise RuntimeError(f"{link.name}: insufficient parcel volume during transport.")
    link.packages = retained
    return displaced


def move_packages(start_node_name, car, flows, t, ctx):
    """Propagate parcels in the uncoupled, source-driven compatibility runner.

    Incoming streams at a junction mix once using accumulated water heat-capacity
    weights. The heat-exchange kernel itself uses a separate massless thermal
    junction and never mutates neighbouring temperatures while evaluating rates.
    This recursive transport adapter is not a circulation-loop solver.
    """
    if not car:
        return
    row = flows.loc[t * ctx.time_step] if hasattr(flows, "columns") else flows
    wn = ctx.wn
    node = wn.get_node(start_node_name)
    node.temperature = car[0]["temperature"]
    for link_name in node.links_out:
        link = wn.get_link(link_name)
        link_flow = abs(float(row[link_name]))
        if link_flow == 0:
            continue
        weight = link_flow / node.outflow
        incoming = []
        for original in car:
            package = original.copy()
            package["volume"] *= weight
            if package["volume"] > 0:
                incoming.append(package)
        if link.thermal_kind in {"pipe", "heater"}:
            incoming = _push_packages(link, incoming, ctx)
        end_name = (
            link.start_node_name if link.end_node_name == start_node_name else link.end_node_name
        )
        end = wn.get_node(end_name)
        if end.node_type != "Junction":
            continue
        end.links_check -= 1
        if end.links_in != 1:
            for package in incoming:
                volume, temperature = package["volume"], package["temperature"]
                capacity = (
                    volume
                    * get_property(temperature, "w_rho", ctx.interpolators)
                    * get_property(temperature, "w_cp", ctx.interpolators)
                )
                total = end.mix_capacity + capacity
                if total > 0:
                    end.temperature = (
                        end.temperature * end.mix_capacity + temperature * capacity
                    ) / total
                end.mix_capacity = total
                end.volume += volume
            incoming = (
                [make_package(end.volume, end.temperature, "JUNCTION")] if end.volume > 0 else []
            )
        if end.links_check == 0:
            move_packages(end_name, incoming, row, t, ctx)


def get_temp_dics(results, ctx):
    """Compatibility batch adapter using the bounded network heat kernel.

    For networks with live controls, use run_coupled instead.
    No live-temperature TMV algorithm is executed here.
    """
    if not np.isfinite(ctx.time_step) or ctx.time_step <= 0:
        raise ValueError("time_step must be finite and positive.")
    if not np.isfinite(ctx.duration) or ctx.duration < 0:
        raise ValueError("duration must be finite and nonnegative.")
    initialise_temperature(ctx)
    wn = ctx.wn
    flows, demands = results.link["flowrate"], results.node["demand"]
    statuses = results.link.get("status")
    intervals = int(round(ctx.duration / ctx.time_step))
    if not np.isclose(intervals * ctx.time_step, ctx.duration, rtol=1e-12, atol=1e-12):
        raise ValueError(
            "The compatibility batch adapter requires duration divisible by time_step; the heat kernel accepts arbitrary intervals."
        )
    histories = {"links": [], "nodes": []}

    def record():
        histories["links"].append({name: link.temperature for name, link in wn.links()})
        histories["nodes"].append({name: node.temperature for name, node in wn.nodes()})

    record()
    for name in list(ctx.q_dics):
        link = wn.get_link(name)
        if link.thermal_kind not in {"pipe", "heater"}:
            ctx.q_dics.pop(name)
        else:
            update_heat(ctx.q_dics, name, 0.0, 0.0, 0.0)
    for t in range(intervals):
        time = t * ctx.time_step
        flow_row = flows.iloc[max(0, flows.index.searchsorted(time, side="right") - 1)]
        demand_row = demands.iloc[max(0, demands.index.searchsorted(time, side="right") - 1)]
        for name, node in wn.nodes():
            node.volume, node.mix_capacity = 0.0, 0.0
            node.links_out = []
            node.links_in = node.links_check = 0
            node.outflow = float(demand_row[name]) if node.node_type == "Junction" else 0.0
        for name, link in wn.links():
            flow = float(flow_row[name])
            direction = 1 if flow > 0 else -1 if flow < 0 else 0
            if direction:
                upstream = wn.get_node(
                    link.start_node_name if direction > 0 else link.end_node_name
                )
                downstream = wn.get_node(
                    link.end_node_name if direction > 0 else link.start_node_name
                )
                upstream.links_out.append(name)
                upstream.outflow += abs(flow)
                downstream.links_in += 1
                downstream.links_check += 1
                if (
                    link.thermal_kind in {"pipe", "heater"}
                    and link.start_node_packages != upstream.name
                ):
                    link.packages.reverse()
                link.start_node_packages = upstream.name
            if link.thermal_kind in {"pipe", "heater"}:
                normalise_packages(link, ctx, stagnant=(direction == 0))
                link.heater_transport_heat_J = 0.0
            link.flow_direction = direction
        status = None
        if ctx._buoyancy.valves and statuses is not None and not statuses.empty:
            position = statuses.index.searchsorted(time, side="right") - 1
            if position >= 0:
                status = statuses.iloc[position]
        summary = advance_heat_exchange(ctx, flow_row.to_dict(), ctx.time_step, link_status=status)
        refresh_temperature_proxies(ctx)
        for name, reservoir in wn.reservoirs():
            if reservoir.outflow > 0:
                car = [
                    make_package(
                        reservoir.outflow * ctx.time_step,
                        reservoir.temperature,
                        "COLD_SOURCE",
                    )
                ]
                move_packages(name, car, flow_row, t, ctx)
        for name, link in wn.pipes():
            if link.thermal_kind in {"pipe", "heater"}:
                normalise_packages(link, ctx)
                update_heat(
                    ctx.q_dics,
                    name,
                    summary.radial_heat_out_J[name] / ctx.time_step,
                    summary.net_heat_J[name],
                    ctx.time_step,
                )
                if link.thermal_kind == "heater" and name in ctx.q_dics:
                    entry = ctx.q_dics[name]
                    entry.setdefault("heater_heat_added", [0.0])
                    entry.setdefault("sum_heater", 0.0)
                    energy = summary.heater_heat_J[name] + link.heater_transport_heat_J
                    entry["heater_heat_added"].append(energy)
                    entry["sum_heater"] += energy
        for _, link in wn.links():
            if link.thermal_kind not in {"pipe", "heater"}:
                link.temperature = wn.get_node(link.start_node_name).temperature
        record()
    return {"temperatures": histories}


# ==========================================================================
# Initial water parcels and thermal boundaries
# ==========================================================================

_MERGE_ROUNDOFF = 8 * np.finfo(float).eps
_MERGE_VOLUME_FRACTION = 1e-12


def make_package(volume, temperature, pipe, surface_inner=None, surface_outer=None):
    return dict(
        volume=float(volume),
        temperature=float(temperature),
        old_temperature=float(temperature),
        old_pipe=pipe,
        temperature_s_in=float(temperature if surface_inner is None else surface_inner),
        temperature_s_ex_air=float(temperature if surface_outer is None else surface_outer),
    )


# ==========================================================================
# Straight pipe sections
# ==========================================================================

# The turn from one link to the next is independent of inclination to the floor.
# Include exactly 1° despite round-off in the normalised dot product.
_MIN_ALIGNMENT = cos(radians(1.0)) - 8 * np.finfo(float).eps


def _aligned_parts(nodes, xyz):
    """Split a gently curving chain until each link follows its end-to-end axis.

    Check local turns when joining neighbours. This second check catches a
    series of small turns that would otherwise accumulate into a large bend.
    Return index bounds in the original chain, including both endpoint nodes.
    """
    points = np.asarray([xyz[node] for node in nodes])
    steps = np.diff(points, axis=0)
    directions = steps / np.linalg.norm(steps, axis=1)[:, None]
    pending = [(0, len(steps))]
    while pending:
        first, last = pending.pop()
        if last == first + 1:
            yield first, last
            continue
        axis = points[last] - points[first]
        span = np.linalg.norm(axis)
        if span > 1e-9:
            axis /= span
            if np.all(directions[first:last] @ axis >= _MIN_ALIGNMENT):
                yield first, last
                continue
            # Put the break at the greatest deviation from the straight line.
            offsets = points[first + 1:last] - points[first]
            normal = offsets - (offsets @ axis)[:, None] * axis
            split = first + 1 + int(np.argmax(np.sum(normal**2, axis=1)))
        else:
            split = (first + last) // 2
        pending.extend(((split, last), (first, split)))


def _pipe_runs(wn, pipes, demand_nodes, scale, *, inclined_only=False):
    """Yield ordered pipe IDs and node IDs, independent of hydraulic direction.

    A straight union may carry a minor loss. Only geometry, specification
    and topology determine continuity. A check valve ends the section at
    the outlet of its EPANET pipe. Ambiguous geometry stays ungrouped.
    """
    if not isfinite(scale) or scale <= 0:
        raise ValueError("Use a finite, positive plan scale.")
    stops = set(demand_nodes)
    xyz = {}
    for key, node in wn.junctions():
        if node.emitter_coefficient or any(d.base_value for d in node.demand_timeseries_list):
            stops.add(key)
        xy = node.coordinates
        if xy is None or None in xy or node.elevation is None:
            continue
        point = (xy[0] / scale, xy[1] / scale, node.elevation)
        if all(map(isfinite, point)):
            xyz[key] = point

    kinds = pipes.get("element_type", {})
    materials = pipes.get("pipe_material", {})
    thickness = pipes.get("e_pipe_m", {})
    ends, turns, at_node = {}, {}, {}
    for key, pipe in wn.pipes():
        if kinds.get(key, "pipe") != "pipe":
            continue
        a, b = pipe.start_node_name, pipe.end_node_name
        if pipe.check_valve:
            stops.add(b)
        # A vertex is a plan point without a measured intermediate elevation.
        if a not in xyz or b not in xyz or pipe.vertices or not int(pipe.initial_status):
            if not inclined_only:
                yield (key,), (a, b)
            continue
        dx, dy, dz = (q - p for p, q in zip(xyz[a], xyz[b]))
        span = hypot(dx, dy, dz)
        if inclined_only and (abs(dz) <= 1e-9 or hypot(dx, dy) <= 1e-9):
            continue
        if span <= 1e-9:
            yield (key,), (a, b)
            continue
        ends[key] = (a, b)
        # Both tangents point away from their common node. Straight is -1.
        turns[key, a] = (dx / span, dy / span, dz / span)
        turns[key, b] = (-dx / span, -dy / span, -dz / span)
        at_node.setdefault(a, []).append(key)
        at_node.setdefault(b, []).append(key)

    neighbour = {}
    for node, pair in at_node.items():
        if node in stops or len(pair) != 2 or len(wn.get_links_for_node(node)) != 2:
            continue
        left, right = pair
        if (abs(wn.get_link(left).diameter - wn.get_link(right).diameter) > 1e-9
                or materials.get(left) != materials.get(right)
                or abs(thickness.get(left, 0.) - thickness.get(right, 0.)) > 1e-9):
            continue
        u, v = turns[left, node], turns[right, node]
        if inclined_only and u[2] * v[2] >= 0:
            continue
        if -sum(x * y for x, y in zip(u, v)) >= _MIN_ALIGNMENT:
            neighbour[left, node] = right
            neighbour[right, node] = left

    # Starting at the free ends also covers return loops and disconnected pipes.
    used = set()
    starts = sorted((node, name) for name, pair in ends.items()
                    for node in pair if (name, node) not in neighbour)
    for node, name in starts:
        if name in used:
            continue
        links, nodes = [], [node]
        while name is not None and name not in used:
            used.add(name)
            links.append(name)
            a, b = ends[name]
            node = b if node == a else a
            nodes.append(node)
            name = neighbour.get((name, node))
        if len(links) <= 2:
            yield tuple(links), tuple(nodes)
        else:
            for first, last in _aligned_parts(nodes, xyz):
                yield tuple(links[first:last]), tuple(nodes[first:last + 1])
    # A closed curve with no free end has no single straight entrance.
    for name in sorted(ends.keys() - used):
        yield (name,), ends[name]


def pipe_inclination(pipe, plan_units_per_metre=1.0):
    """Return the absolute elevation angle [rad] of a pipe in the scaled plan."""
    start, end = pipe.start_node, pipe.end_node
    dx = end.coordinates[0] - start.coordinates[0]
    dy = end.coordinates[1] - start.coordinates[1]
    z_start = start.base_head if start.node_type == "Reservoir" else start.elevation
    z_end = end.base_head if end.node_type == "Reservoir" else end.elevation
    plan_distance = np.hypot(dx, dy) / plan_units_per_metre
    return float(np.arctan2(abs(z_end - z_start), plan_distance))


def pipe_section_lengths(wn, pipes, *, demand_nodes=(), plan_units_per_metre=1.0):
    """Return internal and external section lengths by ordinary pipe ID [m].

    Use the SI pipe table and the column names of the demand patterns.
    The scaled drawing determines the turns. Only physical pipe lengths
    contribute to the sums. Changes of insulation or surrounding solid
    split the external section even if the internal diameter stays constant.
    """
    inside, outside = {}, {}
    layers = [pipes.get(k, {}) for k in
              ("e_insulator_m", "k_insulator_W_mK", "z_wall_m", "k_wall_W_mK")]

    def surface(name):
        insulating, k_ins, solid, k_wall = (column.get(name, 0.) for column in layers)
        return insulating, k_ins if insulating else 0., solid, k_wall if solid else 0.

    def length(names):
        return fsum(wn.get_link(name).length for name in names)

    for chain, _ in _pipe_runs(wn, pipes, demand_nodes, plan_units_per_metre):
        inside.update(dict.fromkeys(chain, length(chain)))
        for _, part in groupby(chain, key=surface):
            names = tuple(part)
            outside.update(dict.fromkeys(names, length(names)))
    return inside, outside


def detect_inclined_runs(wn, inputs, *, plan_units_per_metre=1.0):
    """Identify straight inclined descents for the buoyancy entry criterion.

    Use the same local and overall 1° tolerance as for radial heat transfer.
    Follow the chain downhill. Vertical pipes and level pipes have their own
    buoyancy treatment. Return lengths by link and ordered IDs by upper node.
    """
    lengths, descents = {}, {}
    for chain, nodes in _pipe_runs(
        wn, inputs.pipes, inputs.patterns.columns, plan_units_per_metre, inclined_only=True
    ):
        if len(chain) < 2:
            continue
        a, b = wn.get_node(nodes[0]), wn.get_node(nodes[-1])
        if a.elevation < b.elevation:
            a, b = b, a
            chain = chain[::-1]
        if a.name in descents:
            raise ValueError(
                f"Multiple descents at {a.name}. Specify the inclined sections explicitly."
            )
        descents[a.name] = list(chain)
        length = fsum(wn.get_link(k).length for k in chain)
        # Restore rounding lost when splitting the physical length into INP
        # cells. Use the scaled span only when the two already agree to 1 nm.
        xy = np.subtract(b.coordinates, a.coordinates) / plan_units_per_metre
        span = hypot(*xy, a.elevation - b.elevation)
        if abs(length - span) <= 1e-9:
            length = span
        lengths.update(dict.fromkeys(chain, length))
    return lengths, descents


def _volume_tolerance(volume):
    """Absolute and relative volume tolerance used in water transport (m³)."""
    return 1e-15 + 1e-10 * abs(volume)


def _buoyancy_entry_zone_links(ctx):
    """Apply the one-diameter overlap approximation to explicit straight descents."""
    wn = ctx.wn
    options = ctx.thermal_options
    entry = set()
    ctx._entry_fractions = {}
    diagnostics = []
    for upper, chain in options.buoyancy_entry_zone_runs.items():
        node = upper
        first = wn.get_node(upper)
        top = first.elevation
        internal_diameter_m = wn.get_link(chain[0]).diameter
        length = 0.0
        drops = [0.0]
        order = [upper]
        for name in chain:
            pipe = wn.get_link(name)
            if pipe.link_type != "Pipe" or not np.isclose(
                pipe.diameter, internal_diameter_m, rtol=0, atol=1e-9
            ):
                raise ValueError(
                    f"{upper}: entry-zone run must have one constant internal diameter."
                )
            if node == pipe.start_node_name:
                node = pipe.end_node_name
            elif node == pipe.end_node_name:
                node = pipe.start_node_name
            else:
                raise ValueError(f"{name}: entry-zone run must be contiguous from its upper node.")
            drop = top - wn.get_node(node).elevation
            if drop <= drops[-1]:
                raise ValueError(f"{name}: entry-zone run must descend from its upper node.")
            drops.append(drop)
            order.append(node)
            length += pipe.length
        # Apply the same two tests to user-supplied and detected runs.
        scale = options.orientation_map_units_per_metre
        points = np.array([(*np.divide(wn.get_node(k).coordinates, scale),
                            wn.get_node(k).elevation) for k in order])
        axis = points[-1] - points[0]
        steps = np.diff(points, axis=0)
        directions = steps / np.linalg.norm(steps, axis=1)[:, None]
        if (np.any(directions @ (axis / np.linalg.norm(axis)) < _MIN_ALIGNMENT)
                or np.any(np.sum(directions[:-1] * directions[1:], axis=1) < _MIN_ALIGNMENT)):
            raise ValueError(f"{upper}: entry-zone run must form one straight line.")
        for name in chain:
            if not np.isclose(
                options.inclined_run_length_m_by_link[name], length, rtol=0, atol=1e-8
            ):
                raise ValueError(
                    f"{name}: configured run length differs from its summed pipe lengths."
                )
        # A one-diameter fall occurs at s = D L / total fall along a straight run.
        # The nodes encode the equivalent drop directly, independent of mesh size.
        effective_drop = 0.0
        distance = 0.0
        applied = 0.0
        parts = {}
        for i, (name, near, far) in enumerate(zip(chain, drops[:-1], drops[1:])):
            if options.buoyancy_entry_zone_mode == "volume":
                # Interpolate within the crossing link, allowing for small
                # angle differences. Measure from the higher end in either
                # INP orientation. Snap only a volume indistinguishable
                # from the rounding allowance in parcel transport.
                pipe = wn.get_link(name)
                f = min(1.0, max(0.0, (internal_diameter_m - near) / (far - near)))
                distance += f * pipe.length
                volume = np.pi * pipe.diameter**2 * pipe.length / 4
                if min(f, 1 - f) * volume <= _volume_tolerance(volume):
                    f = float(f >= 0.5)
                ctx._entry_fractions[name] = (order[i], f)
                applied += f * pipe.length
                if f == 1:
                    entry.add(name)
                elif f > 0:
                    parts[name] = f
                continue
            if far <= internal_diameter_m + 1e-8:
                entry.add(name)
                effective_drop = far
            elif near < internal_diameter_m - 1e-8:
                distance = internal_diameter_m * length / drops[-1]
                if options.buoyancy_entry_zone_mode == "exact":
                    raise ValueError(
                        f"{name}: split the pipe at the entry-zone boundary ({distance:.6f} m from {upper}), or explicitly select whole_cell mode."
                    )
                entry.add(name)
                effective_drop = far
        theoretical = min(internal_diameter_m, drops[-1]) * length / drops[-1]
        effective = effective_drop * length / drops[-1]
        if options.buoyancy_entry_zone_mode == "volume":
            theoretical, effective = distance, applied
        diagnostics.append(
            dict(
                upper_node=upper,
                partial_entry_fractions=parts,
                mode=options.buoyancy_entry_zone_mode,
                theoretical_entry_length_m=theoretical,
                effective_entry_length_m=effective,
                mesh_extension_m=max(0.0, effective - theoretical),
                entry_links=[n for n in chain if n in entry],
            )
        )
    # Setup-only metadata; reporting must distinguish geometric and mesh cutoffs.
    wn._buoyancy_entry_zone_diagnostics = diagnostics
    return entry


def initialise_temperature(ctx, *, demand_nodes=()):
    """Initialise the thermal stores and derive pipe sections for this network.

    Each ordinary pipe starts with the wall at its own initial bulk-water
    temperature unless a saved snapshot supplies a separate wall state.
    Both surface estimates are internal to the heat calculation.
    Include scheduled outlet IDs in demand_nodes so zero base demands still
    interrupt a straight pipe. Heaters are ideal thermostatted water volumes.
    """
    plan_scale = ctx.thermal_options.orientation_map_units_per_metre
    inclined_runs = ctx.thermal_options.inclined_run_length_m_by_link
    unused_inclined_links = set(inclined_runs)
    entry_zone = _buoyancy_entry_zone_links(ctx)
    wn = ctx.wn
    for _, node in wn.nodes():
        node.temperature = ctx.source_temperature if node.node_type == "Reservoir" else 0.0
        node.links = []
    for name, link in wn.links():
        link.flow_direction = 0
        link._entry_sections = None
        link.entry_volume = 0.0
        link.entry_upper_node = None
        link.start_node_packages = link.start_node_name
        if link.link_type != "Pipe":
            link.thermal_kind = "accessory"
            link.packages, link.volume, link.temperature = [], 0.0, 0.0
            continue
        row = ctx.pipes_df.loc[name]
        link.thermal_kind = row.get("element_type", "pipe")
        if link.thermal_kind in {"boundary", "excluded"}:
            link.volume, link.packages = 0.0, []
            link.temperature = (
                float(row["source_T_C"])
                if link.thermal_kind == "boundary"
                else ctx.source_temperature
            )
            if link.thermal_kind == "boundary":
                link.source_temperature = link.temperature
            ctx.q_dics.pop(name, None)
            continue
        (
            room,
            initial,
            material,
            wall,
            k_ins,
            insulation,
            k_solid,
            depth,
            insulated,
            solid,
        ) = get_pipe_properties(name, ctx.pipes_df)
        link.temperature_infinity = room
        link.insulator, link.wall = insulated, solid
        link.k_insulator, link.k_wall = k_ins, k_solid
        link.mat_pipe, link.e_link = material, wall
        link.e_insulator, link.z_wall = insulation, depth
        link.volume = link.length * np.pi * link.diameter**2 / 4
        if link.volume <= 0:
            raise ValueError(f"{name}: physical pipes require positive length and diameter.")
        start, end = wn.get_node(link.start_node_name), wn.get_node(link.end_node_name)
        z_start = start.base_head if start.node_type == "Reservoir" else start.elevation
        z_end = end.base_head if end.node_type == "Reservoir" else end.elevation
        run_length = inclined_runs.get(name)
        # Only the buoyancy entry criterion uses the configured descent length.
        reference_length = link.length
        if run_length is not None:
            if link.thermal_kind != "pipe" or run_length + 1e-9 < link.length:
                raise ValueError(
                    f"{name}: inclination run must be an ordinary pipe span at least as long as its cell."
                )
            reference_length = run_length
            unused_inclined_links.remove(name)
        link.theta = pipe_inclination(link, plan_scale)
        link.high_node = (
            [None]
            if name in entry_zone or link.theta <= np.arctan(link.diameter / reference_length)
            else [link.end_node_name if z_end > z_start else link.start_node_name]
        )
        if link.thermal_kind == "heater":
            target = row.get("heater_T_C")
            if target is None or not np.isfinite(target):
                raise ValueError(f"{name}: a finite heater_T is required.")
            link.heater_temperature = float(target)
            initial = link.heater_temperature
        link.temperature = initial
        if ctx.thermal_options.separate_pipe_wall:
            wall_start = (
                initial
                if link.thermal_kind == "heater" or not wall
                else float(row.get("initial_pipe_wall_T_C", initial))
            )
            if not isfinite(wall_start):
                raise ValueError(f"{name}: invalid initial wall temperature.")
            link.pipe_wall_temperature = wall_start
        link.temperature_s_in = link.temperature_s_ex_air = initial
        link.packages = [make_package(link.volume, initial, name)]
        if name in ctx._entry_fractions:
            _initialise_entry(link, *ctx._entry_fractions[name], row)
        if (not link._entry_sections and "initial_entry_fraction" in row
                and np.isfinite(row["initial_entry_fraction"])):
            raise ValueError(f"{name}: snapshot contains a split absent from the model.")
        start.links.append(name)
        end.links.append(name)
    if unused_inclined_links:
        raise ValueError(
            f"Inclination runs refer to unknown or nonphysical pipes: {sorted(unused_inclined_links)}."
        )
    # Compute once per initialisation, independently of the direction of flow.
    inside, outside = pipe_section_lengths(
        wn, ctx.pipes_df, demand_nodes=demand_nodes, plan_units_per_metre=plan_scale
    )
    for name, link in wn.pipes():
        if link.thermal_kind in {"pipe", "heater"}:
            link.pipe_length = inside.get(name, link.length)
            link.exposed_length = outside.get(name, link.length)
    # Physical topology remains fixed throughout a coupled run; only flows and
    # valve states change. Reinitialisation explicitly rebuilds this map.
    ctx._thermal_components = _components(wn)
    ctx._buoyancy = _BuoyancyPaths(wn, ctx._thermal_components)
    ctx._wall_geometry = None
    from .inputs import network_heaters

    ctx.heater_groups = network_heaters(ctx)
    refresh_temperature_proxies(ctx)


def _capacity_density(link, temperature, interpolators):
    value = get_property(temperature, "w_rho", interpolators) * get_property(
        temperature, "w_cp", interpolators
    )
    ratio = ((link.diameter + 2 * link.e_link) ** 2 - link.diameter**2) / link.diameter**2
    if ratio:
        value += (
            ratio
            * get_property(temperature, link.mat_pipe + "_rho", interpolators)
            * get_property(temperature, link.mat_pipe + "_cp", interpolators)
        )
    return value


def normalise_packages(link, ctx, *, stagnant=False):
    """Keep deliberate within-element stagnant and near-isothermal merging.

    Heat-capacity weights conserve the frozen-property sensible-energy balance.
    No parcels are merged between separate mesh elements.
    """
    if getattr(link, "_entry_sections", None):
        # A flow preview may own a shallow copy of the hydraulic link.
        # Merge within each fixed section on private parcel lists only.
        parts = [copy(section) for section in link._entry_sections]
        # The adjacent-parcel rule groups water from the inlet onwards.
        # Use flow order within each section, just as in an ordinary pipe.
        reverse = link.start_node_packages != link.start_node_name
        for part, parcels in zip(parts, _entry_packages(link)):
            part.packages = parcels[::-1] if reverse else parcels
            normalise_packages(part, ctx, stagnant=stagnant)
            if reverse:
                part.packages.reverse()
        _combine_sections(link, *parts)
        return
    if len(link.packages) == 1:
        package = link.packages[0]
        volume = package["volume"]
        if not volume > 0 or not abs(volume - link.volume) <= _volume_tolerance(link.volume):
            raise RuntimeError(f"{link.name}: parcel volume no longer matches pipe volume.")
        package.setdefault("old_temperature", package["temperature"])
        for field in ("temperature", "temperature_s_in", "temperature_s_ex_air"):
            # A sole parcel fills its section. Dividing by a near-zero
            # geometric remainder would amplify rounding at the boundary.
            value = package[field]
            if not isinstance(link, _ThermalSection):
                value = value * volume / link.volume
            setattr(link, field, value)
        return
    valid = [p for p in link.packages if p["volume"] > 0]
    if not valid:
        raise RuntimeError(f"{link.name}: no water parcels remain.")

    def merge_capacity(temperature):
        if ctx.thermal_options.separate_pipe_wall:
            return _rho_cp(ctx, temperature)
        return _capacity_density(link, temperature, ctx.interpolators)

    def merge(a, b):
        if "indicator_history" in a or "indicator_history" in b:
            from .indicators import merge_package_histories

            a["indicator_history"] = merge_package_histories([a, b])
        va, vb = a["volume"], b["volume"]
        if "water_age_s" in a or "water_age_s" in b:
            a["water_age_s"] = (va * a.get("water_age_s", 0.0) + vb * b.get("water_age_s", 0.0)) / (
                va + vb
            )
        ca = va * merge_capacity(a["temperature"])
        cb = vb * merge_capacity(b["temperature"])
        a["temperature"] = (ca * a["temperature"] + cb * b["temperature"]) / (ca + cb)
        for field in ("temperature_s_in", "temperature_s_ex_air"):
            a[field] = (va * a[field] + vb * b[field]) / (va + vb)
        a["volume"] = va + vb
        a["old_temperature"] = a["temperature"]

    def merge_group(group):
        if len(group) == 1:
            return group[0].copy()
        weights = [p["volume"] * merge_capacity(p["temperature"]) for p in group]
        volume = sum(p["volume"] for p in group)
        temperature = sum(w * p["temperature"] for w, p in zip(weights, group)) / sum(weights)
        inner = sum(p["volume"] * p["temperature_s_in"] for p in group) / volume
        outer = sum(p["volume"] * p["temperature_s_ex_air"] for p in group) / volume
        result = make_package(volume, temperature, link.name, inner, outer)
        if any("water_age_s" in p for p in group):
            result["water_age_s"] = (
                sum(p["volume"] * p.get("water_age_s", 0.0) for p in group) / volume
            )
        if any("indicator_history" in p for p in group):
            from .indicators import merge_package_histories

            result["indicator_history"] = merge_package_histories(group)
        return result

    tolerance = ctx.thermal_options.merge_temperature_tolerance_C
    near_uniform = False
    if not stagnant and tolerance is not None and len(valid) > 1:
        temperatures = [p["temperature"] for p in valid]
        minimum, maximum = min(temperatures), max(temperatures)
        roundoff = _MERGE_ROUNDOFF * max(1.0, abs(minimum), abs(maximum))
        near_uniform = maximum - minimum <= tolerance + roundoff

    if len(valid) == 1:
        valid[0].setdefault("old_temperature", valid[0]["temperature"])
        result = valid
    elif stagnant or near_uniform:
        # Merge simultaneously, so unequal-temperature capacities do not depend
        # on iteration order as they would in repeated pairwise merging.
        result = [merge_group(valid)]
    else:
        if ctx.thermal_options.merge_adjacent_packages and tolerance is not None:
            groups, group = [], []
            minimum, maximum = float("inf"), -float("inf")
            for package in valid:
                low, high = (
                    min(minimum, package["temperature"]),
                    max(maximum, package["temperature"]),
                )
                roundoff = _MERGE_ROUNDOFF * max(1, abs(low), abs(high))
                if group and high - low > tolerance + roundoff:
                    groups.append(merge_group(group))
                    group = []
                    low = high = package["temperature"]
                group.append(package)
                minimum, maximum = low, high
            if group:
                groups.append(merge_group(group))
            valid = groups
        result = []
        for package in valid:
            package.setdefault("old_temperature", package["temperature"])
            if result and (
                abs(result[-1]["temperature"] - package["temperature"]) < 1e-10
                or min(result[-1]["volume"], package["volume"])
                < link.volume * _MERGE_VOLUME_FRACTION
            ):
                merge(result[-1], package)
            else:
                result.append(package.copy())
    if not abs(sum(p["volume"] for p in result) - link.volume) <= _volume_tolerance(link.volume):
        raise RuntimeError(f"{link.name}: parcel volume no longer matches pipe volume.")
    link.packages = result
    for field in ("temperature", "temperature_s_in", "temperature_s_ex_air"):
        setattr(link, field, sum(p[field] * p["volume"] for p in result) / link.volume)


def refresh_temperature_proxies(ctx):
    """Stagnant zero-volume node values are proxies, not independent heat stores."""
    components = getattr(ctx, "_thermal_components", None) or _components(ctx.wn)
    values = {}
    for _, link in ctx.wn.pipes():
        if link.thermal_kind not in {"pipe", "heater"}:
            continue
        packages = (
            link.packages
            if link.start_node_packages == link.start_node_name
            else list(reversed(link.packages))
        )
        for name, package in (
            (link.start_node_name, packages[0]),
            (link.end_node_name, packages[-1]),
        ):
            values.setdefault(components[name], []).append(
                (package["volume"], package["temperature"])
            )
    boundaries = _boundary_temperatures(ctx, components)
    for name, node in ctx.wn.nodes():
        root = components[name]
        if root in boundaries:
            node.temperature = boundaries[root]
        elif root in values:
            node.temperature = sum(v * t for v, t in values[root]) / sum(v for v, _ in values[root])
    for _, link in ctx.wn.links():
        if link.thermal_kind not in {"pipe", "heater"}:
            link.temperature = ctx.wn.get_node(link.start_node_name).temperature


# ==========================================================================
# Admissible transport directions
# ==========================================================================


def infer_flow_directions(wn, demand_nodes, *, tmv_names=()):
    started = perf_counter()
    demand_nodes = set(demand_nodes)
    unknown = demand_nodes - set(wn.node_name_list)
    if unknown:
        raise ValueError(f"Unknown potential demand nodes: {sorted(unknown)}")
    sources = set(wn.reservoir_name_list) | set(wn.tank_name_list)
    sinks = demand_nodes | sources
    explicit = {}
    adj = {n: [] for n in wn.node_name_list}
    rev = {n: [] for n in wn.node_name_list}
    ports = {f"V{port}_{name}" for name in tmv_names for port in ("H", "C")}
    for name, link in wn.links():
        a, b = link.start_node_name, link.end_node_name
        if getattr(link, "check_valve", False):
            explicit[name] = "check_valve"
        elif link.link_type == "Pump":
            explicit[name] = "pump"
            sources.add(b)
            sinks.add(a)
        elif name in ports:
            explicit[name] = "managed_TMV_inlet"
        adj[a].append((b, name))
        rev[b].append((a, name))
        if name not in explicit:
            adj[b].append((a, name))
            rev[a].append((b, name))

    def reachable(starts, graph, omit):
        seen = set(starts)
        todo = list(starts)
        while todo:
            a = todo.pop()
            for b, name in graph[a]:
                if name != omit and b not in seen:
                    seen.add(b)
                    todo.append(b)
        return seen

    directions = {}
    reasons = {}
    for name, link in wn.links():
        if name in explicit:
            directions[name] = 1
            reasons[name] = explicit[name]
            continue
        rs = reachable(sources, adj, name)
        rt = reachable(sinks, rev, name)
        a, b = link.start_node_name, link.end_node_name
        positive = a in rs and b in rt
        negative = b in rs and a in rt
        directions[name] = (
            1 if positive and not negative else -1 if negative and not positive else 0
        )
        reasons[name] = (
            "connectivity_one_way_path" if directions[name] else "both_possible_or_unresolved"
        )
    return directions, dict(
        method="conservative_connectivity_paths_v1",
        labels={"1": "positive", "-1": "negative", "0": "both"},
        counts=dict(
            Counter({str(k): sum(v == k for v in directions.values()) for k in (1, -1, 0)})
        ),
        sources=sorted(sources),
        sinks=sorted(sinks),
        reasons=reasons,
        initialization_wall_s=perf_counter() - started,
        hydraulic_solves=0,
    )


def initialise_flow_directions(wn, demand_nodes, *, tmv_names=()):
    directions, summary = infer_flow_directions(wn, demand_nodes, tmv_names=tmv_names)
    wn._transport_allowed_directions = directions
    wn._transport_direction_initialization = summary
    return summary


def direction_flow(wn, name, value):
    """The same sign interpretation for thermal sampling of native states."""
    allowed = getattr(wn, "_transport_allowed_directions", {}).get(name, 0)
    if not allowed:
        link = wn.get_link(name)
        if getattr(link, "check_valve", False) or link.link_type == "Pump":
            allowed = 1
    return 0.0 if allowed and value * allowed < 0 else value


# ==========================================================================
# Interpretation of native flow directions
# ==========================================================================

FLOW_INTERPRETATION = "native_one_way_zero_flow_filter_v2"


class TransportFlows(dict):
    """A filtered map can be reused by previews and committed transport."""


def _one_way(link):
    return bool(getattr(link, "check_valve", False) or link.link_type == "Pump")


def clean_transport_flows(wn, flows, options, *, demands_m3_s=None):
    """Apply a local sign filter without inspecting demands or changing hydraulics.

    ``demands_m3_s`` is retained for call compatibility only. In particular it
    cannot cause redistribution of an accepted pipe flow or another EPANET solve.
    """
    cutoff = float(options.zero_flow_tolerance_m3_s)
    direction_map = getattr(wn, "_transport_allowed_directions", None)
    if (
        isinstance(flows, TransportFlows)
        and flows.network_identity == id(wn)
        and flows.option_key == cutoff
        and getattr(flows, "direction_map_identity", None) == id(direction_map)
    ):
        wn._last_transport_direction_guard = flows.guard_diagnostics
        return flows, flows.discarded
    answer = TransportFlows()
    blocked = {}
    blocked_paths = {}
    directions = direction_map or {}
    discarded = 0.0
    for name, link in wn.links():
        native = float(flows[name])
        if not isfinite(native):
            raise ValueError(f"{name}: nonfinite hydraulic flow.")
        value = 0.0 if abs(native) <= cutoff else native
        if native < 0 and _one_way(link):
            value = 0.0
            blocked[name] = -native * 60000
        allowed = directions.get(name, 0)
        if allowed and native * allowed < 0:
            value = 0.0
            blocked_paths[name] = abs(native) * 60000
        answer[name] = value
        if value == 0.0:
            discarded = max(discarded, abs(native))
    answer.network_identity = id(wn)
    answer.direction_map_identity = id(direction_map)
    answer.option_key = cutoff
    answer.discarded = discarded
    answer.guard_diagnostics = dict(
        method=FLOW_INTERPRETATION,
        corrected=bool(blocked or blocked_paths),
        blocked_one_way_reverse_Lmin=blocked,
        blocked_direction_flow_Lmin=dict(blocked, **blocked_paths),
        path_direction_filter=bool(directions),
        native_hydraulic_state_unchanged=True,
        other_link_flows_adjusted=False,
        hydraulic_rebalances=0,
        additional_hydraulic_solves=0,
        continuity_residual_policy="diagnostic_only",
        existing_magnitude_cutoff_m3_s=cutoff,
    )
    wn._last_transport_direction_guard = answer.guard_diagnostics
    return answer, discarded


def record_transport_guard(ctx, raw, effective, dt):
    """Count completed physical intervals, never speculative preview volumes."""
    stats = getattr(ctx, "transport_check_valve_guard", None)
    if stats is None:
        stats = ctx.transport_check_valve_guard = dict(
            method=FLOW_INTERPRETATION,
            committed_intervals=0,
            corrected_intervals=0,
            maximum_absolute_flow_adjustment_Lmin=0.0,
            check_valves={},
            one_way_devices={},
            native_hydraulic_state_unchanged=True,
            other_link_flows_adjusted=False,
            hydraulic_rebalances=0,
            additional_hydraulic_solves=0,
            continuity_residual_policy="diagnostic_only",
            reconciliation_solver=dict(calls=0, wall_s=0.0),
            direction_map=dict(getattr(ctx.wn, "_transport_allowed_directions", {})),
            direction_initialization=getattr(ctx.wn, "_transport_direction_initialization", {}),
            direction_filtered_links={},
        )
    clock = getattr(ctx, "_transport_guard_elapsed_s", 0.0)
    stats["committed_intervals"] += 1
    ctx._transport_guard_elapsed_s = clock + dt
    diagnostic = getattr(effective, "guard_diagnostics", {})
    blocked = diagnostic.get(
        "blocked_direction_flow_Lmin", diagnostic.get("blocked_one_way_reverse_Lmin", {})
    )
    stats["corrected_intervals"] += bool(blocked)
    for name, reverse_Lmin in blocked.items():
        row = stats["direction_filtered_links"].setdefault(
            name,
            dict(
                intervals=0,
                first_time_s=clock,
                last_time_s=clock,
                maximum_reverse_Lmin=0.0,
                raw_reverse_volume_L=0.0,
                transport_reverse_volume_L=0.0,
            ),
        )
        row["allowed_direction"] = getattr(ctx.wn, "_transport_allowed_directions", {}).get(name, 1)
        if _one_way(ctx.wn.get_link(name)):
            stats["one_way_devices"][name] = row
        if getattr(ctx.wn.get_link(name), "check_valve", False):
            stats["check_valves"][name] = row
        row["intervals"] += 1
        row["last_time_s"] = clock
        row["maximum_reverse_Lmin"] = max(row["maximum_reverse_Lmin"], reverse_Lmin)
        row["raw_reverse_volume_L"] += reverse_Lmin * dt / 60
        row["raw_forbidden_volume_L"] = row["raw_reverse_volume_L"]
        row["transport_reverse_volume_L"] += max(0.0, -effective[name]) * dt * 1000
        row["transport_forbidden_volume_L"] = row["transport_reverse_volume_L"]
        stats["maximum_absolute_flow_adjustment_Lmin"] = max(
            stats["maximum_absolute_flow_adjustment_Lmin"], reverse_Lmin
        )


# ==========================================================================
# Conservative water transport over hydraulic intervals
# ==========================================================================


@dataclass(frozen=True)
class TransportOptions:
    zero_flow_tolerance_m3_s: float = 2e-8
    balance_absolute_tolerance_m3_s: float = 1e-7
    balance_relative_tolerance: float = 1e-4
    advection_method: str = "sequential"
    max_transport_events: int = 1000000
    # Used only by the retained, explicitly selected comparison backend.
    advection_fraction: float = 1.0
    max_transport_steps: int = 1000000

    def __post_init__(self):
        if self.advection_method not in {"sequential", "residence_reference"}:
            raise ValueError("advection_method must be sequential or residence_reference.")
        for name in (
            "zero_flow_tolerance_m3_s",
            "balance_absolute_tolerance_m3_s",
            "balance_relative_tolerance",
        ):
            value = getattr(self, name)
            if not np.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and nonnegative.")
        if not 0 < self.advection_fraction <= 1:
            raise ValueError("advection_fraction must lie in (0,1].")
        for name in ("max_transport_steps", "max_transport_events"):
            value = getattr(self, name)
            if isinstance(value, bool) or int(value) != value or value < 1:
                raise ValueError(f"{name} must be a positive integer.")


@dataclass
class ThermalIntervalSummary:
    elapsed_s: float
    transport_steps: int
    heat_substeps: int
    minimum_heat_substep_s: float
    net_heat_J: dict[str, float]
    radial_heat_out_J: dict[str, float]
    heater_heat_J: dict[str, float]
    boundary_heat_J: float
    source_transport_energy_J: float
    demand_transport_energy_J: float
    maximum_node_flow_imbalance_m3_s: float
    maximum_discarded_flow_m3_s: float
    maximum_heat_balance_residual_J: float
    transport_events: int = 0
    rejected_heat_substeps: int = 0
    advective_heater_heat_J: dict | None = None


@dataclass
class _Stream:
    flow: float
    segments: list  # Chronological (duration_s, temperature_C) pieces.


@dataclass(frozen=True)
class AdvectionPreview:
    """Read-only inlet histories for fixed trial flows, without transport or heat."""

    node_streams: dict  # node -> chronological (duration_s, temperature_C) pieces
    transport_events: int
    maximum_node_flow_imbalance_m3_s: float
    maximum_discarded_flow_m3_s: float


def preview_advection(ctx, flows_m3_s, demands_m3_s, dt_s, *, nodes, options=None, prepare=False):
    """Preview actual incoming water at nodes across arbitrarily many pipes.

    This uses the sequential front planner without changing parcels, their
    orientation, temperature proxies, heater energy or heat-tracking records.
    Trial flows are prescribed, not a hydraulic capacity test. No heat exchange
    is predicted during this preview, consistent with transport-then-heat.
    """
    options = options or TransportOptions()
    if not np.isfinite(dt_s) or dt_s <= 0:
        raise ValueError("A stream preview requires a finite positive interval.")
    if options.advection_method != "sequential":
        raise ValueError("Stream previews require sequential advection.")
    nodes = tuple(nodes)
    unknown = set(nodes) - set(ctx.wn.node_name_list)
    if unknown:
        raise ValueError(f"Unknown preview nodes: {sorted(unknown)}.")
    flows, discarded = clean_flows(ctx.wn, flows_m3_s, options, demands_m3_s=demands_m3_s)
    initial_packages = None
    if prepare:
        # Mirror the production pre-transport merge/orientation on private
        # parcel copies, without merging any real pipe or rewinding water.
        initial_packages = {}
        for name, link in ctx.wn.pipes():
            if link.thermal_kind not in {"pipe", "heater"} or not flows[name]:
                continue
            private = copy(link)
            private.packages = [p.copy() for p in link.packages]
            start = link.start_node_name if flows[name] > 0 else link.end_node_name
            if private.start_node_packages != start:
                private.packages.reverse()
                private.start_node_packages = start
            normalise_packages(private, ctx, stagnant=False)
            initial_packages[name] = (start, private.packages)
    histories, imbalance, events = _advect_unrestricted(
        ctx,
        flows,
        demands_m3_s,
        float(dt_s),
        _routing(ctx, flows),
        options,
        preview_nodes=nodes,
        initial_packages=initial_packages,
    )
    return AdvectionPreview(histories, events, imbalance, discarded)


def _rho_cp(ctx, temperature):
    return get_property(temperature, "w_rho", ctx.interpolators) * get_property(
        temperature, "w_cp", ctx.interpolators
    )


def clean_flows(wn, flows, options, *, demands_m3_s=None):
    """Read accepted native flows; reverse one-way residuals transport zero."""
    return clean_transport_flows(wn, flows, options, demands_m3_s=demands_m3_s)


def prepare_packages(ctx, flows):
    """Orient flowing parcels and merge stopped links before any heat prediction."""
    for name, link in ctx.wn.pipes():
        if link.thermal_kind not in {"pipe", "heater"}:
            continue
        flow = flows[name]
        if flow:
            start = link.start_node_name if flow > 0 else link.end_node_name
            if link.start_node_packages != start:
                link.packages.reverse()
                link.start_node_packages = start
        normalise_packages(link, ctx, stagnant=(flow == 0))


def _routing(ctx, flows):
    wn = ctx.wn
    graph = nx.DiGraph()
    graph.add_nodes_from(wn.node_name_list)
    incoming = {name: [] for name in wn.node_name_list}
    outgoing = {name: [] for name in wn.node_name_list}
    sources = {name: ctx.source_temperature for name, _ in wn.reservoirs()}
    for _, pipe in wn.pipes():
        if pipe.thermal_kind == "boundary":
            sources[pipe.end_node_name] = pipe.source_temperature
    for name, link in wn.links():
        flow = flows[name]
        if flow == 0:
            continue
        start, end = (
            (link.start_node_name, link.end_node_name)
            if flow > 0
            else (link.end_node_name, link.start_node_name)
        )
        incoming[end].append(name)
        outgoing[start].append(name)
        if link.thermal_kind not in {"pipe", "heater"}:
            graph.add_edge(start, end)
    if not nx.is_directed_acyclic_graph(graph):
        raise ValueError(
            "A directed loop contains only zero-volume accessories; add a physical pipe."
        )
    return tuple(nx.topological_sort(graph)), incoming, outgoing, sources


def _append(segments, duration, temperature):
    if duration <= 0:
        return
    if segments and abs(segments[-1][1] - temperature) < 1e-12:
        segments[-1] = (segments[-1][0] + duration, temperature)
    else:
        segments.append((float(duration), float(temperature)))


def _mix(ctx, streams, duration):
    if len(streams) == 1:
        return list(streams[0].segments)
    positions = [0] * len(streams)
    ends = [stream.segments[0][0] for stream in streams]
    elapsed, result = 0.0, []
    while elapsed < duration:
        end = min(min(ends), duration)
        temperatures = [s.segments[p][1] for s, p in zip(streams, positions)]
        weights = [s.flow * _rho_cp(ctx, t) for s, t in zip(streams, temperatures)]
        mixed = sum(w * t for w, t in zip(weights, temperatures)) / sum(weights)
        _append(result, end - elapsed, mixed)
        elapsed = end
        if elapsed >= duration:
            break
        for i, stream in enumerate(streams):
            if ends[i] <= elapsed + 1e-13 * max(1, duration):
                if positions[i] + 1 < len(stream.segments):
                    positions[i] += 1
                    ends[i] += stream.segments[positions[i]][0]
                else:
                    ends[i] = duration
        if end <= 0:
            raise RuntimeError("A nonpositive stream duration prevented junction mixing.")
    return result


def _withdraw(link, volume, duration, flow):
    if volume > link.volume * (1 + 1e-10):
        raise RuntimeError(f"{link.name}: transport exceeded one pipe volume.")
    remaining, segments = volume, []
    while remaining > 0 and link.packages:
        package = link.packages[-1]
        take = min(remaining, package["volume"])
        _append(segments, take / flow, package["temperature"])
        remaining -= take
        if take == package["volume"]:
            link.packages.pop()
        else:
            package["volume"] -= take
    if remaining > link.volume * 1e-10:
        raise RuntimeError(f"{link.name}: insufficient old outlet water.")
    if not segments:
        raise RuntimeError(f"{link.name}: empty outgoing stream.")
    # Close roundoff in times, without adding a real thermal front or water parcel.
    correction = duration - sum(dt for dt, _ in segments)
    dt, temperature = segments[-1]
    segments[-1] = (dt + correction, temperature)
    return _Stream(flow, segments)


def _advect(ctx, flows, demands, duration, routing, options):
    wn = ctx.wn
    order, incoming, outgoing, sources = routing
    streams, heater_heat = {}, {}
    for name, link in wn.pipes():
        flow = abs(flows[name])
        if link.thermal_kind in {"pipe", "heater"} and flow:
            streams[name] = _withdraw(link, flow * duration, duration, flow)
    source_energy, demand_energy, imbalance = 0.0, 0.0, 0.0
    for name in order:
        node = wn.get_node(name)
        inputs = [streams[link] for link in incoming[name]]
        outflow = sum(abs(flows[link]) for link in outgoing[name])
        demand = max(0.0, float(demands.get(name, 0))) if node.node_type == "Junction" else 0.0
        inflow = sum(s.flow for s in inputs)
        if name in sources:
            segments = [(duration, sources[name])]
        elif inputs:
            residual = abs(inflow - outflow - demand)
            imbalance = max(imbalance, residual)
            segments = _mix(ctx, inputs, duration)
        else:
            segments = [(duration, node.temperature)]
        node.temperature = segments[-1][1]
        energy_per_flow = sum(dt * _rho_cp(ctx, t) * t for dt, t in segments)
        demand_energy += demand * energy_per_flow
        if name in sources:
            source_energy += outflow * energy_per_flow - sum(
                s.flow * sum(dt * _rho_cp(ctx, t) * t for dt, t in s.segments) for s in inputs
            )
        for link_name in outgoing[name]:
            link, flow = wn.get_link(link_name), abs(flows[link_name])
            if link.thermal_kind in {"pipe", "heater"}:
                packages = []
                for dt, temperature in reversed(segments):
                    if link.thermal_kind == "heater":
                        heater_heat[link_name] = heater_heat.get(
                            link_name, 0.0
                        ) + flow * dt * _rho_cp(ctx, temperature) * (
                            link.heater_temperature - temperature
                        )
                        temperature = link.heater_temperature
                    packages.append(make_package(flow * dt, temperature, link_name))
                link.packages = packages + link.packages
            else:
                streams[link_name] = _Stream(flow, list(segments))
    return heater_heat, source_energy, demand_energy, imbalance


def refresh_flowing_nodes(ctx, flows, routing):
    """Instantaneous flow-weighted junction values; stagnant values remain proxies."""
    refresh_temperature_proxies(ctx)
    order, incoming, outgoing, sources = routing
    values = {}
    for name, link in ctx.wn.pipes():
        if link.thermal_kind in {"pipe", "heater"} and flows[name]:
            values[name] = link.packages[-1]["temperature"]
    for name in order:
        node = ctx.wn.get_node(name)
        if name in sources:
            node.temperature = sources[name]
        elif incoming[name]:
            weights = [abs(flows[link]) * _rho_cp(ctx, values[link]) for link in incoming[name]]
            node.temperature = sum(
                w * values[link] for w, link in zip(weights, incoming[name])
            ) / sum(weights)
        for link_name in outgoing[name]:
            link = ctx.wn.get_link(link_name)
            if link.thermal_kind not in {"pipe", "heater"}:
                values[link_name] = node.temperature
                link.temperature = node.temperature


def _history_append(history, time, temperature):
    """Piecewise constant history: (change time, new temperature)."""
    if history and abs(history[-1][1] - temperature) < 1e-12:
        return
    if history and history[-1][0] == time:
        history[-1] = (float(time), float(temperature))
    else:
        history.append((float(time), float(temperature)))


def _history_segments(history, start, end):
    """Yield chronological duration/temperature pieces within a time window."""
    position = max(0, bisect_right(history, (start, float("inf"))) - 1)
    while position < len(history) and start < end:
        stop = min(end, history[position + 1][0]) if position + 1 < len(history) else end
        if stop > start:
            yield stop - start, history[position][1]
        start = stop
        position += 1


def _front_time(time, transit, carry):
    """Add one transit time and carry the rounding error to the next link.

    A front can cross many short pipes in one interval. Store the low part
    of the sum alongside the event, using the larger addend first.
    """
    if time == 0.0:
        return transit, 0.0
    increment = transit + carry
    arrival = time + increment
    if time >= increment:
        return arrival, (time - arrival) + increment
    return arrival, (increment - arrival) + time


def _arrival_at(affected, node, carry):
    """Simultaneous arrivals at a junction share its resolved event time."""
    if node in affected and affected[node] != carry:
        carry = 0.0
    affected[node] = carry


def _retained_inflow(history, transit, duration, *, timed=False):
    """Return the inlet water still in the pipe, newest first.

    The observation window is one transit time long at most. Its edges can
    coincide with front arrivals computed by summing several transit times.
    Align those edges to numerical precision. A microscopic rounding error
    would otherwise carry a complete history into the next interval.
    """
    start = max(0.0, duration - transit)
    end = duration
    # Bound clock round-off by the existing small-parcel merge threshold.
    tolerance = min(8 * ulp(duration), _MERGE_VOLUME_FRACTION * transit)
    for time, value in reversed(history):
        if time >= duration - tolerance:
            continue
        left = start if time <= start + tolerance else time
        if left < end:
            yield end - left, (value, left, end) if timed else value
        if left == start:
            break
        end = left


def _retained_original(packages, volume, displaced):
    """Keep the upstream portion of the original water in flow order."""
    remaining = volume - displaced
    roundoff = 8 * ulp(volume)
    for parcel in packages:
        if remaining <= roundoff:
            break
        take = min(remaining, parcel["volume"])
        if take > 0:
            yield take, parcel
            remaining -= take


def _advect_unrestricted(
    ctx, flows, demands, duration, routing, options, *, preview_nodes=None, initial_packages=None
):
    """Resolve all moving fronts before committing final pipe contents.

    Every physical outlet initially supplies its old downstream water. A change
    at a pipe inlet schedules an outlet change after that pipe's own transit
    time. At each arrival time all simultaneous inputs are updated before the
    zero-volume accessory DAG mixes them. No heat solver or global substep is
    invoked while fronts move, including multiple turns around a closed loop.
    """
    wn = ctx.wn
    order, incoming, outgoing, sources = routing
    rank = {name: i for i, name in enumerate(order)}
    links = {name: wn.get_link(name) for name, q in flows.items() if q}
    endpoints, physical, old_packages, transit = {}, {}, {}, {}
    values, histories, planned_temperature = {}, {}, {}
    events, sequence = [], 0
    maximum_imbalance = 0.0

    def schedule(name, time, temperature, carry=0.0):
        nonlocal sequence
        if time > duration:
            return
        if sequence >= options.max_transport_events:
            raise RuntimeError("Transport front-event limit reached; interval not completed.")
        heapq.heappush(events, (float(time), sequence, name, float(temperature), carry))
        sequence += 1

    for name, link in links.items():
        endpoints[name] = (
            (link.start_node_name, link.end_node_name)
            if flows[name] > 0
            else (link.end_node_name, link.start_node_name)
        )
        if link.thermal_kind not in {"pipe", "heater"}:
            continue
        physical[name] = link
        start, packages = (initial_packages or {}).get(name) or (
            link.start_node_packages,
            link.packages,
        )
        old_packages[name] = [p.copy() for p in packages]
        if start != endpoints[name][0]:
            old_packages[name].reverse()
        transit[name] = link.volume / abs(flows[name])
        if not np.isfinite(transit[name]) or transit[name] <= 0:
            raise RuntimeError(f"{name}: invalid positive pipe transit time.")
        if link.thermal_kind == "heater":
            values[name] = link.heater_temperature
            histories[name] = [(0.0, link.heater_temperature)]
            continue
        chronological = list(reversed(old_packages[name]))
        values[name] = chronological[0]["temperature"]
        histories[name] = [(0.0, values[name])]
        elapsed = 0.0
        previous = values[name]
        for package in chronological:
            temperature = package["temperature"]
            if abs(temperature - previous) >= 1e-12:
                schedule(name, elapsed, temperature)
            elapsed += package["volume"] / abs(flows[name])
            previous = temperature
        planned_temperature[name] = previous

    # The hydraulic balance is constant throughout this transport operation.
    for name in order:
        if name in sources:
            continue
        node = wn.get_node(name)
        inflow = sum(abs(flows[n]) for n in incoming[name])
        outflow = sum(abs(flows[n]) for n in outgoing[name])
        demand = max(0.0, float(demands.get(name, 0))) if node.node_type == "Junction" else 0.0
        residual = abs(inflow - outflow - demand)
        maximum_imbalance = max(maximum_imbalance, residual)

    node_histories = {name: [] for name in order}

    def propagate(affected, time, *, initialise=False):
        queue = [rank[name] for name in affected]
        heapq.heapify(queue)
        queued = set(queue)
        while queue:
            index = heapq.heappop(queue)
            name = order[index]
            node = wn.get_node(name)
            if name in sources:
                temperature = sources[name]
            elif incoming[name]:
                inputs = incoming[name]
                if len(inputs) == 1:
                    temperature = values[inputs[0]]
                else:
                    weights = [abs(flows[n]) * _rho_cp(ctx, values[n]) for n in inputs]
                    temperature = sum(w * values[n] for w, n in zip(weights, inputs)) / sum(weights)
            else:
                temperature = node.temperature
            history = node_histories[name]
            if not initialise and history and abs(history[-1][1] - temperature) < 1e-12:
                continue
            _history_append(history, time, temperature)
            if preview_nodes is None:
                node.temperature = temperature
            for link_name in outgoing[name]:
                link = links[link_name]
                if link_name in physical:
                    if link.thermal_kind == "heater":
                        continue
                    if abs(planned_temperature[link_name] - temperature) >= 1e-12:
                        carry = 0.0 if initialise else affected[name]
                        arrival, error = _front_time(time, transit[link_name], carry)
                        if arrival <= time:
                            raise RuntimeError(f"{link_name}: front arrival cannot advance time.")
                        schedule(link_name, arrival, temperature, error)
                        planned_temperature[link_name] = temperature
                else:
                    values[link_name] = temperature
                    _history_append(histories.setdefault(link_name, []), time, temperature)
                    target = endpoints[link_name][1]
                    downstream = rank[target]
                    if not initialise:
                        _arrival_at(affected, target, affected[name])
                    if not initialise and downstream not in queued:
                        heapq.heappush(queue, downstream)
                        queued.add(downstream)

    propagate(order, 0.0, initialise=True)
    processed = 0
    while events:
        time = events[0][0]
        affected = {}
        # Equal-time fronts must mix together, rather than create artificial
        # intermediate-temperature parcels from arbitrary link iteration order.
        while events and events[0][0] == time:
            _, _, name, temperature, carry = heapq.heappop(events)
            values[name] = temperature
            _history_append(histories[name], time, temperature)
            _arrival_at(affected, endpoints[name][1], carry)
            processed += 1
        propagate(affected, time)

    if preview_nodes is not None:
        return (
            {
                name: tuple(_history_segments(node_histories[name], 0.0, duration))
                for name in preview_nodes
            },
            maximum_imbalance,
            processed,
        )

    observer = getattr(ctx, "observe_arrivals", None)
    if observer is not None:
        observer(node_histories, duration)

    # Reconstruct just the water retained at the final time. Incoming stream
    # pieces may have crossed many preceding pipes and split at any junction.
    for name, link in physical.items():
        flow = abs(flows[name])
        inlet = node_histories[endpoints[name][0]]
        packages = [
            make_package(
                flow * dt,
                (link.heater_temperature if link.thermal_kind == "heater" else temperature),
                name,
            )
            for dt, temperature in _retained_inflow(inlet, transit[name], duration)
        ]
        for take, old in _retained_original(old_packages[name], link.volume, flow * duration):
            packages.append(dict(old, volume=take))
        if not packages:
            raise RuntimeError(f"{name}: transport left no retained pipe water.")
        correction = link.volume - sum(p["volume"] for p in packages)
        if abs(correction) > _volume_tolerance(link.volume):
            raise RuntimeError(f"{name}: parcel volume no longer matches pipe volume.")
        max(packages, key=lambda p: p["volume"])["volume"] += correction
        link.packages = packages
        if getattr(link, "_entry_sections", None):
            # Equal inlet temperatures can hide distinct ages and histories.
            # Keep the fixed boundary before assigning either to moving water.
            _store_section_packages(link, *_entry_packages(link))

    def energy(history):
        return sum(
            dt * _rho_cp(ctx, temperature) * temperature
            for dt, temperature in _history_segments(history, 0.0, duration)
        )

    heater_heat, source_energy, demand_energy = {}, 0.0, 0.0
    for name in order:
        node = wn.get_node(name)
        demand = max(0.0, float(demands.get(name, 0))) if node.node_type == "Junction" else 0.0
        if demand:
            demand_energy += demand * energy(node_histories[name])
        if name in sources:
            source_energy += sum(abs(flows[n]) for n in outgoing[name]) * energy(
                node_histories[name]
            ) - sum(abs(flows[n]) * energy(histories[n]) for n in incoming[name])
    for name, link in physical.items():
        if link.thermal_kind == "heater":
            heater_heat[name] = abs(flows[name]) * sum(
                dt * _rho_cp(ctx, temperature) * (link.heater_temperature - temperature)
                for dt, temperature in _history_segments(
                    node_histories[endpoints[name][0]], 0.0, duration
                )
            )
    return heater_heat, source_energy, demand_energy, maximum_imbalance, processed


def _empty_interval(ctx, dt_s, discarded):
    """Initialise a transport summary without changing water or wall states."""
    names = [n for n, p in ctx.wn.pipes() if p.thermal_kind in {"pipe", "heater"}]
    heaters = [n for n in names if ctx.wn.get_link(n).thermal_kind == "heater"]
    return ThermalIntervalSummary(
        elapsed_s=float(dt_s),
        transport_steps=0,
        heat_substeps=0,
        minimum_heat_substep_s=float(dt_s),
        net_heat_J=dict.fromkeys(names, 0.0),
        radial_heat_out_J=dict.fromkeys(names, 0.0),
        heater_heat_J=dict.fromkeys(heaters, 0.0),
        boundary_heat_J=0.0,
        source_transport_energy_J=0.0,
        demand_transport_energy_J=0.0,
        maximum_node_flow_imbalance_m3_s=0.0,
        maximum_discarded_flow_m3_s=discarded,
        maximum_heat_balance_residual_J=0.0,
    )


def advance_thermal_interval(ctx, flows_m3_s, demands_m3_s, dt_s, *, options=None, link_status=None):
    """Solve hydraulics, displace and merge parcels, then integrate heat exchange.

    Heat substeps evolve the final parcel layout only. They do not replay
    transport, move parcels back, change flows or re-operate TMVs. The previous
    residence-limited split backend remains opt-in for local comparisons only.
    Pass the current EPANET link_status mapping to respect closed FCVs and
    check valves throughout the interval, including any thermal substeps.
    """
    options = options or TransportOptions()
    if not np.isfinite(dt_s) or dt_s < 0:
        raise ValueError("A thermal interval must be finite and nonnegative.")
    indicator = getattr(ctx, "indicators", None)
    if indicator is not None and options.advection_method != "sequential":
        raise ValueError("Passive indicator histories currently require sequential advection.")
    if dt_s == 0:
        # No elapsed time means no reversal, stagnant merge or history update.
        _, discarded = clean_flows(ctx.wn, flows_m3_s, options, demands_m3_s=demands_m3_s)
        return _empty_interval(ctx, dt_s, discarded)
    if options.advection_method == "residence_reference":
        return _advance_residence_reference(
            ctx, flows_m3_s, demands_m3_s, dt_s, options=options, link_status=link_status
        )
    flows, discarded = clean_flows(ctx.wn, flows_m3_s, options, demands_m3_s=demands_m3_s)
    prepare_packages(ctx, flows)
    routing = _routing(ctx, flows)
    heater_heat, source_energy, demand_energy, imbalance, events = {}, 0.0, 0.0, 0.0, 0
    if indicator is not None:
        indicator.begin_interval(flows, demands_m3_s, dt_s, routing, options)
    moving = any(flows[name] and p.thermal_kind in {"pipe", "heater"} for name, p in ctx.wn.pipes())
    if moving:
        heater_heat, source_energy, demand_energy, imbalance, events = _advect_unrestricted(
            ctx, flows, demands_m3_s, dt_s, routing, options
        )
        if indicator is not None:
            indicator.apply_plan()
        for name, pipe in ctx.wn.pipes():
            if pipe.thermal_kind in {"pipe", "heater"}:
                normalise_packages(pipe, ctx, stagnant=(flows[name] == 0))
    elif indicator is not None:
        indicator.apply_plan()  # Even fully stagnant parcels continue to age.
    heat = advance_heat_exchange(ctx, flows, dt_s, link_status=link_status)
    for name, value in heater_heat.items():
        heat.heater_heat_J[name] += value
    refresh_flowing_nodes(ctx, flows, routing)
    record_transport_guard(ctx, flows_m3_s, flows, dt_s)
    return ThermalIntervalSummary(
        elapsed_s=float(dt_s),
        transport_steps=int(moving),
        heat_substeps=heat.accepted_substeps,
        minimum_heat_substep_s=heat.minimum_substep_s,
        net_heat_J=heat.net_heat_J,
        radial_heat_out_J=heat.radial_heat_out_J,
        heater_heat_J=heat.heater_heat_J,
        boundary_heat_J=heat.boundary_heat_J,
        source_transport_energy_J=source_energy,
        demand_transport_energy_J=demand_energy,
        maximum_node_flow_imbalance_m3_s=imbalance,
        maximum_discarded_flow_m3_s=discarded,
        maximum_heat_balance_residual_J=heat.maximum_balance_residual_J,
        transport_events=events,
        rejected_heat_substeps=heat.rejected_substeps,
        advective_heater_heat_J=dict(heater_heat),
    )


def _advance_residence_reference(ctx, flows_m3_s, demands_m3_s, dt_s, *, options, link_status=None):
    """One hydraulic interval: half heat, simultaneous transport, half heat.

    All internal heat/transport steps remain private. FCV settings and hydraulic
    flows are held for this interval; the controller updates at the next hydraulic
    state. Small numerical flows are explicitly filtered with a reported maximum.
    """
    if not np.isfinite(dt_s) or dt_s < 0:
        raise ValueError("A thermal interval must be finite and nonnegative.")
    flows, discarded = clean_flows(ctx.wn, flows_m3_s, options, demands_m3_s=demands_m3_s)
    prepare_packages(ctx, flows)
    routing = _routing(ctx, flows)
    result = _empty_interval(ctx, dt_s, discarded)
    names = result.net_heat_J
    heaters = result.heater_heat_J
    residence_times = []
    for name in names:
        link, flow = ctx.wn.get_link(name), flows[name]
        if flow:
            residence_times.append(link.volume / abs(flow))

    def heat(duration):
        summary = advance_heat_exchange(ctx, flows, duration, link_status=link_status)
        result.heat_substeps += summary.accepted_substeps
        result.rejected_heat_substeps += summary.rejected_substeps
        if summary.accepted_substeps:
            result.minimum_heat_substep_s = min(
                result.minimum_heat_substep_s, summary.minimum_substep_s
            )
        for name in names:
            result.net_heat_J[name] += summary.net_heat_J[name]
            result.radial_heat_out_J[name] += summary.radial_heat_out_J[name]
        for name in heaters:
            result.heater_heat_J[name] += summary.heater_heat_J[name]
        result.boundary_heat_J += summary.boundary_heat_J
        result.maximum_heat_balance_residual_J = max(
            result.maximum_heat_balance_residual_J, summary.maximum_balance_residual_J
        )

    elapsed = 0.0
    if not residence_times:
        heat(dt_s)
        refresh_flowing_nodes(ctx, flows, routing)
        record_transport_guard(ctx, flows_m3_s, flows, dt_s)
        return result
    limit = min(residence_times) * options.advection_fraction
    while elapsed < dt_s:
        if result.transport_steps >= options.max_transport_steps:
            raise RuntimeError(
                "Transport substep limit reached before completing the hydraulic interval."
            )
        remaining = dt_s - elapsed
        step = min(remaining, limit)
        if step <= 0 or elapsed + step <= elapsed:
            raise RuntimeError("Transport substep cannot advance time.")
        heat(step / 2)
        heater_heat, source_energy, demand_energy, imbalance = _advect(
            ctx, flows, demands_m3_s, step, routing, options
        )
        for name in names:
            normalise_packages(ctx.wn.get_link(name), ctx, stagnant=(flows[name] == 0))
        heat(step / 2)
        for name, energy in heater_heat.items():
            result.heater_heat_J[name] += energy
        result.source_transport_energy_J += source_energy
        result.demand_transport_energy_J += demand_energy
        result.maximum_node_flow_imbalance_m3_s = max(
            result.maximum_node_flow_imbalance_m3_s, imbalance
        )
        result.transport_steps += 1
        elapsed = float(dt_s) if step == remaining else elapsed + step
    refresh_flowing_nodes(ctx, flows, routing)
    record_transport_guard(ctx, flows_m3_s, flows, dt_s)
    return result
