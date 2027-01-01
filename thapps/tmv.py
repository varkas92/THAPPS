"""Resolve mixing-valve requests from current temperatures and upstream water profiles."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import asdict, dataclass, replace
from math import isfinite
from time import perf_counter

import numpy as np

from .hydraulics import HydraulicConvergenceError
from .properties import get_property
from .temperature import clean_flows, direction_flow, preview_advection

# ==========================================================================
# Mixer hierarchy, flow requests and temperature targets
# ==========================================================================


@dataclass(frozen=True)
class TMVState:
    name: str
    mode: str
    target_T_C: float | None
    hot_inlet_T_C: float
    cold_inlet_T_C: float
    hot_fraction: float
    requested_flow_m3_s: float
    hot_setting_m3_s: float
    cold_setting_m3_s: float
    predicted_mixed_T_C: float
    hot_endpoint_T_C: float | None = None
    cold_endpoint_T_C: float | None = None
    temperature_basis: str = "endpoint"


def hot_fraction(
    hot,
    cold,
    target,
    *,
    previous=0.5,
    equal_tolerance_C=1e-9,
    hot_capacity=1.0,
    cold_capacity=1.0,
):
    """Nominal port identities stay fixed, including reversed inlet temperatures.

    An unreachable high target selects the nominal hot port; an unreachable low
    target selects the nominal cold port. Between inlet temperatures the signed
    mixing equation handles either temperature ordering. Equal inlets at target
    retain the previous position (one half on first use).
    """
    if not np.isfinite([hot, cold, target, previous]).all():
        raise ValueError("TMV temperatures and previous fraction must be finite.")
    if not 0 <= previous <= 1:
        raise ValueError("The previous hot fraction must lie between zero and one.")
    if (
        not np.isfinite([hot_capacity, cold_capacity]).all()
        or min(hot_capacity, cold_capacity) <= 0
    ):
        raise ValueError("Inlet volumetric heat capacities must be finite and positive.")
    if target > max(hot, cold):
        return 1.0
    if target < min(hot, cold):
        return 0.0
    if abs(hot - cold) <= equal_tolerance_C:
        return float(previous)
    numerator = cold_capacity * (target - cold)
    denominator = hot_capacity * (hot - target) + numerator
    return float(np.clip(numerator / denominator, 0, 1))


def capacity_density(temperature, interpolators=None):
    """The same rho*cp weighting as junction transport; unity for standalone use."""
    if interpolators is None:
        return 1.0
    value = get_property(temperature, "w_rho", interpolators) * get_property(
        temperature, "w_cp", interpolators
    )
    if not np.isfinite(value) or value <= 0:
        raise ValueError("Water volumetric heat capacity must be finite and positive.")
    return value


def resolve_port_fraction(fraction, total_flow_m3_s, zero_flow_tolerance_m3_s):
    """Use the transport flow resolution while retaining the total mixer flow.

    A sub-resolution side is closed and its entire request is assigned to the
    other side. Exact forced endpoints remain unchanged. If both proposed sides
    are sub-resolution, retain the larger side (nominal hot on an exact tie).
    """
    if zero_flow_tolerance_m3_s <= 0 or total_flow_m3_s <= 0 or fraction in (0.0, 1.0):
        return float(fraction)
    hot = total_flow_m3_s * fraction
    cold = total_flow_m3_s - hot
    if hot <= zero_flow_tolerance_m3_s and cold <= zero_flow_tolerance_m3_s:
        return 1.0 if hot >= cold else 0.0
    if hot <= zero_flow_tolerance_m3_s:
        return 0.0
    if cold <= zero_flow_tolerance_m3_s:
        return 1.0
    return float(fraction)


def mixed_temperature(hot, cold, hot_flow, cold_flow, *, interpolators=None):
    hot_weight = hot_flow * capacity_density(hot, interpolators)
    cold_weight = cold_flow * capacity_density(cold, interpolators)
    if min(hot_flow, cold_flow) < 0 or hot_weight + cold_weight <= 0:
        raise ValueError("Mixing requires nonnegative inlet flows and positive total flow.")
    return (hot_weight * hot + cold_weight * cold) / (hot_weight + cold_weight)


def inlet_pipe(wn, valve_name):
    """Find the unique physical pipe immediately before a nominal FCV inlet.

    A lengthless accessory may occur between the pipe and the FCV. A branch at
    the sensing point is ambiguous: add an explicit physical inlet stub instead
    of silently using a node proxy or an average over unrelated pipes.
    """
    valve = wn.get_link(valve_name)
    node, previous, visited = valve.start_node_name, valve_name, set()
    while True:
        if node in visited:
            raise ValueError(f"{valve_name}: inlet path contains a zero-volume loop.")
        visited.add(node)
        links = [n for n in wn.get_links_for_node(node) if n != previous]
        if len(links) != 1:
            raise ValueError(f"{valve_name}: provide a unique physical pipe at the FCV inlet.")
        link = wn.get_link(links[0])
        if link.thermal_kind in {"pipe", "heater"}:
            return link.name, node
        previous, node = (
            link.name,
            (link.end_node_name if link.start_node_name == node else link.start_node_name),
        )


def endpoint_temperature(wn, pipe_name, node_name):
    """Return the temperature of the water parcel at the pipe end."""
    pipe = wn.get_link(pipe_name)
    if node_name not in (pipe.start_node_name, pipe.end_node_name) or not pipe.packages:
        raise ValueError(f"{pipe_name}: no physical endpoint temperature at {node_name}.")
    package = pipe.packages[0] if pipe.start_node_packages == node_name else pipe.packages[-1]
    temperature = float(package["temperature"])
    if not np.isfinite(temperature):
        raise ValueError(f"{pipe_name}: nonfinite inlet temperature.")
    return temperature


def check_circulation_mode(mode):
    """Validate the operating rule independently of network size or topology."""
    if not isinstance(mode, str) or mode not in ("demand_compensated", "additive", "idle_only"):
        raise ValueError("Choose 'demand_compensated', 'additive' or 'idle_only'.")


def check_circulation_pumps(wn, inputs, mode):
    """Check the workbook before a run and when constructing a controller directly."""
    check_circulation_mode(mode)
    if mode == "additive":
        return
    owners = {}
    pump_ids = set(wn.pump_name_list)
    for name, row in inputs.valves.iterrows():
        pumps = set(row["supplies"]) & pump_ids
        if len(pumps) > 1:
            raise ValueError(f"{name} supplies several pumps. {mode} supports at most one per mixer.")
        for pump in pumps:
            if pump in owners:
                raise ValueError(f"{pump} must appear under only one mixer in Valves.supplies.")
            owners[pump] = name
    missing = (set(inputs.patterns.columns) & pump_ids) - set(owners)
    if missing:
        raise ValueError(
            f"For {mode}, list each scheduled pump under its mixer in Valves.supplies. "
            f"Missing: {', '.join(sorted(missing))}. For a standalone pump use 'additive'."
        )


class TMVController:
    """Build requested port flows in the workbook's child-before-parent order.

    Hot-water demand on a loop includes direct draws and the requested hot
    shares of the next mixers downstream. Both demand-responsive modes
    use that same demand before adding the pump request and splitting the
    supplying mixer's inlet flows. Cold-only demand elsewhere cannot stop
    the pump. EPANET determines the achieved flow.
    """

    def __init__(
        self,
        wn,
        inputs,
        *,
        modes=None,
        targets_C=None,
        interpolators=None,
        circulation_mode="additive",
        zero_flow_tolerance_m3_s=0.0,
    ):
        self.wn, self.inputs = wn, inputs
        self.interpolators = interpolators
        if not np.isfinite(zero_flow_tolerance_m3_s) or zero_flow_tolerance_m3_s < 0:
            raise ValueError("A finite nonnegative zero-flow tolerance is required.")
        self.circulation_mode = circulation_mode
        self.zero_flow_tolerance_m3_s = zero_flow_tolerance_m3_s
        self.pump_requests, self.pump_controls = {}, {}
        self.order = tuple(inputs.tmv_order)
        self.fixture_ids = tuple(n for n in inputs.patterns if n in wn.junction_name_list)
        if set(self.order) != set(inputs.valves.index) or len(self.order) != len(inputs.valves):
            raise ValueError("TMV processing order must include every TMV exactly once.")
        modes, targets_C = dict(modes or {}), dict(targets_C or {})
        unknown = (set(modes) | set(targets_C)) - set(self.order)
        if unknown:
            raise ValueError(f"Unknown TMV overrides: {sorted(unknown)}.")
        self.modes, self.targets, self.sensors = {}, {}, {}
        self.previous = {}
        processed = set()
        known = set(inputs.patterns.columns)
        for name in self.order:
            row = inputs.valves.loc[name]
            mode = modes.get(name, row["mode"])
            if mode not in {"automatic", "full_hot", "full_cold"}:
                raise ValueError(f"{name}: unsupported TMV mode {mode!r}.")
            target = targets_C.get(name, row["target_T_C"])
            target = None if target is None or np.isnan(float(target)) else float(target)
            if mode == "automatic" and (target is None or not np.isfinite(target)):
                raise ValueError(f"{name}: automatic operation requires a finite target.")
            for child in row["supplies"]:
                if child in inputs.valves.index and child not in processed:
                    raise ValueError(f"{name}: child {child} must be processed before its parent.")
                if child not in processed and child not in known:
                    raise ValueError(f"{name}: unknown supplies ID {child!r}.")
            self.modes[name], self.targets[name] = mode, target
            self.sensors[name] = {port: inlet_pipe(wn, f"V{port}_{name}") for port in ("H", "C")}
            processed.add(name)
        check_circulation_pumps(wn, inputs, circulation_mode)

    def calculate(
        self,
        requests_m3_s,
        *,
        inlet_samples=None,
        fractions=None,
        commit=True,
        inlet_sample_provider=None,
    ):
        """Aggregate requests using endpoints or explicit stream moments.

        Experimental interval coupling supplies (temperature, mean rho*cp) per
        port and trial fractions. Speculative calls never change the previous
        accepted positions. Pump metadata describes this call's hierarchy.
        An optional experimental sample provider receives (name, total_m3_s)
        after child/pump aggregation and returns the same H/C sample format.
        """
        inlet_samples, fractions = inlet_samples or {}, fractions or {}
        if inlet_sample_provider is not None and (
            not callable(inlet_sample_provider) or inlet_samples
        ):
            raise ValueError("Use either inlet samples or a callable sample provider.")
        if (set(inlet_samples) | set(fractions)) - set(self.order):
            raise ValueError("Stream samples and fractions must reference known TMVs.")
        if any(not np.isfinite(f) or not 0 <= f <= 1 for f in fractions.values()):
            raise ValueError("Trial fractions must lie in [0, 1].")
        states, settings = {}, {}
        self.pump_requests, self.pump_controls = {}, {}
        # Retain the network-wide diagnostic for older idle-only history readers.
        # Only the loop-specific demand below controls the pump.
        fixture_total = 0.0
        if self.circulation_mode == "idle_only":
            for fixture in self.fixture_ids:
                value = float(requests_m3_s[fixture])
                if not np.isfinite(value) or value < 0:
                    raise ValueError(f"{fixture}: fixture request must be finite and nonnegative.")
                fixture_total += value
        for name in self.order:
            hot_pipe, hot_node = self.sensors[name]["H"]
            cold_pipe, cold_node = self.sensors[name]["C"]
            hot = endpoint_temperature(self.wn, hot_pipe, hot_node)
            cold = endpoint_temperature(self.wn, cold_pipe, cold_node)
            hot_endpoint, cold_endpoint = hot, cold
            capacities = {
                "H": capacity_density(hot, self.interpolators),
                "C": capacity_density(cold, self.interpolators),
            }
            total = 0.0
            pump_children = []
            for child in self.inputs.valves.loc[name, "supplies"]:
                if child in self.wn.pump_name_list:
                    pump_children.append(child)
                    continue
                total += (
                    states[child].hot_setting_m3_s
                    if child in states
                    else float(requests_m3_s[child])
                )
            if not np.isfinite(total) or total < 0:
                raise ValueError(f"{name}: requested flow must be finite and nonnegative.")
            downstream = total
            for pump in pump_children:
                baseline = float(requests_m3_s[pump])
                if not np.isfinite(baseline) or baseline < 0:
                    raise ValueError(
                        f"{pump}: baseline circulation flow must be finite and nonnegative."
                    )
                if self.circulation_mode == "idle_only":
                    effective = 0.0 if downstream > self.zero_flow_tolerance_m3_s else baseline
                elif self.circulation_mode == "demand_compensated":
                    effective = max(0.0, baseline - downstream)
                    if effective <= self.zero_flow_tolerance_m3_s:
                        effective = 0.0
                else:
                    effective = baseline
                self.pump_requests[pump] = effective
                self.pump_controls[pump] = dict(
                    control_mode=self.circulation_mode,
                    owning_tmv=name,
                    baseline_flow_m3_s=baseline,
                    downstream_demand_m3_s=downstream,
                    controlled_request_m3_s=effective,
                )
                if self.circulation_mode == "idle_only":
                    self.pump_controls[pump]["total_fixture_request_m3_s"] = fixture_total
                total += effective
            samples = (
                inlet_sample_provider(name, total)
                if inlet_sample_provider is not None
                else inlet_samples.get(name, {})
            )
            for port, sample in samples.items():
                if port not in capacities:
                    raise ValueError("Stream ports must be H or C.")
                temperature, capacity = sample
                if not np.isfinite([temperature, capacity]).all() or capacity <= 0:
                    raise ValueError(
                        "Stream temperatures/capacities must be finite and capacity positive."
                    )
                if port == "H":
                    hot = float(temperature)
                else:
                    cold = float(temperature)
                capacities[port] = float(capacity)
            mode, target = self.modes[name], self.targets[name]
            hot_capacity, cold_capacity = capacities["H"], capacities["C"]
            fraction = (
                1.0
                if mode == "full_hot"
                else (
                    0.0
                    if mode == "full_cold"
                    else fractions[name]
                    if name in fractions
                    else hot_fraction(
                        hot,
                        cold,
                        target,
                        previous=self.previous.get(name, 0.5),
                        hot_capacity=hot_capacity,
                        cold_capacity=cold_capacity,
                    )
                )
            )
            fraction = resolve_port_fraction(fraction, total, self.zero_flow_tolerance_m3_s)
            if commit:
                self.previous[name] = fraction
            hot_flow = total * fraction
            cold_flow = total - hot_flow
            states[name] = TMVState(
                name,
                mode,
                target,
                hot,
                cold,
                fraction,
                total,
                hot_flow,
                cold_flow,
                (fraction * hot_capacity * hot + (1 - fraction) * cold_capacity * cold)
                / (fraction * hot_capacity + (1 - fraction) * cold_capacity),
                hot_endpoint,
                cold_endpoint,
                (
                    "sampled_upstream"
                    if inlet_sample_provider is not None
                    else "interval_stream"
                    if name in inlet_samples
                    else "endpoint"
                ),
            )
            settings[f"VH_{name}"], settings[f"VC_{name}"] = hot_flow, cold_flow
        return settings, states


# ==========================================================================
# Upstream volume sampling
# ==========================================================================


def sample_window(
    wn,
    pipe_name,
    downstream,
    requested_volume,
    *,
    interpolators=None,
    mixer_nodes=(),
    prior_state=None,
    zero_flow_tolerance_m3_s=2e-8,
    strict_directions=False,
):
    if not math.isfinite(requested_volume) or requested_volume < 0:
        raise ValueError("Requested sample volume must be finite and nonnegative.")
    if not math.isfinite(zero_flow_tolerance_m3_s) or zero_flow_tolerance_m3_s < 0:
        raise ValueError("Flow resolution must be finite and nonnegative.")
    pieces = []
    visited = set()
    path = []
    source_boundary_reached = False
    remaining = requested_volume
    reason = "volume_covered"
    current, node = pipe_name, downstream
    while remaining > 1e-15:
        if current in visited:
            reason = "cycle"
            break
        visited.add(current)
        path.append((current, node))
        link = wn.get_link(current)
        if node not in (link.start_node_name, link.end_node_name):
            raise ValueError(f"{current}: sample endpoint is not on this link.")
        if link.link_type == "Pump":
            reason = "pump"
            break
        if getattr(link, "thermal_kind", "") == "boundary":
            source_boundary_reached = True
            temperature = float(link.source_temperature)
            pieces.append((remaining, temperature))
            remaining = 0.0
            break
        packages = getattr(link, "packages", ())
        if packages:
            sequence = packages if link.start_node_packages == node else reversed(packages)
            for package in sequence:
                if (
                    not math.isfinite(float(package["volume"]))
                    or float(package["volume"]) < 0
                    or not math.isfinite(float(package["temperature"]))
                ):
                    raise ValueError(f"{current}: invalid parcel volume or temperature.")
                volume = min(float(package["volume"]), remaining)
                if volume > 0:
                    pieces.append((volume, float(package["temperature"])))
                    remaining -= volume
                if remaining <= 1e-15:
                    break
        node = link.start_node_name if node == link.end_node_name else link.end_node_name
        if node in mixer_nodes:
            reason = "upstream_tmv"
            break
        if node in wn.reservoir_name_list:
            source_boundary_reached = True
            pieces.append((remaining, float(wn.get_node(node).temperature)))
            remaining = 0.0
            break
        candidates = []
        if prior_state is not None:
            for name in wn.get_links_for_node(node):
                if name == current:
                    continue
                edge = wn.get_link(name)
                q = direction_flow(wn, name, prior_state.link_flow_m3_s.get(name, 0.0))
                incoming = q if edge.end_node_name == node else -q
                if incoming > zero_flow_tolerance_m3_s:
                    candidates.append(name)
        if not candidates and not strict_directions:
            candidates = [
                n
                for n in wn.get_links_for_node(node)
                if n != current and wn.get_link(n).end_node_name == node
            ]
        if len(candidates) != 1:
            reason = "mixing_junction" if len(candidates) > 1 else "no_upstream_path"
            break
        current = candidates[0]
    volume = sum(v for v, _ in pieces)
    if volume:
        weights = [v * capacity_density(t, interpolators) for v, t in pieces]
        capacity = sum(weights)
        mean = sum(weight * t for weight, (_, t) in zip(weights, pieces)) / capacity
        density = capacity / volume
    else:
        mean = endpoint_temperature(wn, pipe_name, downstream)
        density = capacity_density(mean, interpolators)
    temperatures = [t for v, t in pieces if v > 0] or [mean]
    return (mean, density), dict(
        requested_volume_m3=requested_volume,
        sampled_volume_m3=volume,
        coverage=(min(1.0, volume / requested_volume) if requested_volume else 1.0),
        stop_reason=reason,
        visited_links=list(sorted(visited)),
        path=path,
        temperature_C=mean,
        source_boundary_reached=source_boundary_reached,
        temperature_span_C=max(temperatures) - min(temperatures),
    )


class UpstreamVolumeControl:
    """One bottom-up pass; each port samples Q_total * upcoming interval.

    This is an approximation. It does not iterate on the realised port volumes.
    Diagnostic stream measurements, if explicitly enabled by the caller, never
    feed back into its fractions. Sampling caps remain visible in the summary.
    """

    def __init__(self, controller, *, zero_flow_tolerance_m3_s=2e-8):
        self.controller = controller
        self.zero_flow_tolerance_m3_s = zero_flow_tolerance_m3_s
        self.statistics = dict(
            samples=0, capped_samples=0, minimum_coverage=1.0, caps_by_reason={}, capped_ports={}
        )
        self.last_samples = {}

    def calculate(self, requests, duration_s, *, prior_state=None, commit=True):
        if not math.isfinite(duration_s) or duration_s < 0:
            raise ValueError("Sample duration must be finite and nonnegative.")
        controller = self.controller
        self.last_samples = {}

        def provider(name, total):
            if total == 0 or duration_s == 0:
                return {}
            samples = {}
            for port, (pipe, node) in controller.sensors[name].items():
                samples[port], record = sample_window(
                    controller.wn,
                    pipe,
                    node,
                    total * duration_s,
                    interpolators=controller.interpolators,
                    mixer_nodes=controller.order,
                    prior_state=prior_state,
                    zero_flow_tolerance_m3_s=self.zero_flow_tolerance_m3_s,
                )
                self.last_samples[(name, port)] = record
                stats = self.statistics
                stats["samples"] += 1
                stats["minimum_coverage"] = min(stats["minimum_coverage"], record["coverage"])
                if record["coverage"] < 1 - 1e-9:
                    stats["capped_samples"] += 1
                    reason = record["stop_reason"]
                    stats["caps_by_reason"][reason] = stats["caps_by_reason"].get(reason, 0) + 1
                    key = name + "/" + port
                    item = stats["capped_ports"].setdefault(
                        key, dict(count=0, minimum_coverage=1.0)
                    )
                    item["count"] += 1
                    item["minimum_coverage"] = min(item["minimum_coverage"], record["coverage"])
            return samples

        settings, states = controller.calculate(
            requests, inlet_sample_provider=provider, commit=commit
        )
        # A zero-duration terminal snapshot has no future transported volume.
        basis = "upstream_request_volume" if duration_s else "endpoint"
        return settings, {
            name: replace(state, temperature_basis=basis) for name, state in states.items()
        }


# ==========================================================================
# Ordered inlet profiles and pump reachability
# ==========================================================================


@dataclass(frozen=True)
class Piece:
    volume: float
    temperature: float
    capacity: float = 1.0
    proxy_fraction: float = 0.0
    parent_proxy_fraction: float = 0.0


def sample(pieces, volume):
    """Read prefix moments without changing the supplied list."""
    if volume <= 0:
        p = pieces[0]
        return p.temperature, p.capacity, 0.0, 0.0
    remaining, capacity, energy, proxy, parent_proxy = volume, 0.0, 0.0, 0.0, 0.0
    for p in pieces:
        take = min(p.volume, remaining)
        capacity += take * p.capacity
        energy += take * p.capacity * p.temperature
        proxy += take * p.proxy_fraction
        parent_proxy += take * p.parent_proxy_fraction
        remaining -= take
        if remaining <= volume * 1e-12:
            break
    if remaining > volume * 1e-9:
        raise ValueError("Ordered list does not cover the selected volume.")
    return energy / capacity, capacity / volume, proxy, parent_proxy


def _balanced_prefix_fraction(hot, cold, volume, target, preferred):
    """Find a constant split for a non-monotonic pair of temperature profiles.

    As hot volume x increases, take the first x of the hot profile and
    the first V - x of the cold profile. The heat surplus relative to the
    target varies linearly until either selected prefix crosses a parcel
    boundary. Walk the cold list backwards to remove its final portion.
    An exact solution closest to the original port choice wins. If there
    is no solution, the minimum absolute temperature error occurs at a
    boundary, since heat and capacity are both linear on each segment.
    """
    i, j = 0, len(cold) - 1
    hot_left, cold_left = hot[i].volume, cold[j].volume
    capacity = math.fsum(p.volume * p.capacity for p in cold)
    surplus = math.fsum(p.volume * p.capacity * (p.temperature - target) for p in cold)
    x = 0.0
    best = (abs(surplus / capacity), abs(preferred), 0.0)
    while x < volume and i < len(hot) and j >= 0:
        h, c = hot[i], cold[j]
        width = min(hot_left, cold_left, volume - x)
        slope = h.capacity * (h.temperature - target) - c.capacity * (c.temperature - target)
        new_surplus = surplus + slope * width
        if slope and min(surplus, new_surplus) <= 0 <= max(surplus, new_surplus):
            fraction = min(1.0, max(0.0, (x - surplus / slope) / volume))
            best = min(best, (0.0, abs(fraction - preferred), fraction))

        x += width
        capacity += width * (h.capacity - c.capacity)
        surplus = new_surplus
        fraction = min(1.0, x / volume)
        best = min(best, (abs(surplus / capacity), abs(fraction - preferred), fraction))
        hot_left -= width
        cold_left -= width
        if hot_left <= 0:
            i += 1
            if i < len(hot):
                hot_left = hot[i].volume
        if cold_left <= 0:
            j -= 1
            if j >= 0:
                cold_left = cold[j].volume
    return best[2]


def ordered_split(hot, cold, volume, target):
    """Select the hot fraction for one interval using the ordered inlet lists.

    Both lists cover the entire requested volume. A full-port shortcut
    requires every parcel on both sides to support the choice. When the
    two final temperatures suggest a shortcut but an earlier parcel rules
    it out, solve the heat balance over both prefixes. When the final
    temperatures straddle the target, try the ordinary walk first. Revisit
    its split only if a different pair of prefixes improves the mean.
    """
    if not isfinite(volume) or volume <= 0 or not isfinite(target):
        raise ValueError("Finite positive request and finite target required.")
    for pieces in (hot, cold):
        if not pieces or any(
            not isfinite(p.volume + p.temperature + p.capacity) or p.volume <= 0 or p.capacity <= 0
            for p in pieces
        ):
            raise ValueError("Invalid temporary parcel list.")
        if abs(sum(p.volume for p in pieces) - volume) > volume * 1e-9:
            raise ValueError("Each temporary inlet list must cover V exactly.")
    last_h, last_c = hot[-1].temperature, cold[-1].temperature
    if max(last_h, last_c) <= target:
        if all(p.temperature <= target for stream in (hot, cold) for p in stream):
            return 1.0, "last_package_full_hot"
        return _balanced_prefix_fraction(hot, cold, volume, target, 1.0), "heat_balance"
    if min(last_h, last_c) > target:
        if all(p.temperature > target for stream in (hot, cold) for p in stream):
            return 0.0, "last_package_full_cold"
        return _balanced_prefix_fraction(hot, cold, volume, target, 0.0), "heat_balance"
    i = j = 0
    rh, rc = hot[0].volume, cold[0].volume
    used_h = used_c = residual = capacity = 0.0
    tolerance = volume * 1e-12
    for _ in range(4 * (len(hot) + len(cold)) + 10):
        remaining = volume - used_h - used_c
        if remaining <= tolerance:
            fraction = min(1.0, max(0.0, used_h / volume))
            # A local choice can exhaust one inlet before an opposite
            # temperature front arrives. Compare interval means only when
            # the walk has left a resolvable error in kelvin.
            if abs(residual) > 1e-9 * capacity:
                alternate = _balanced_prefix_fraction(hot, cold, volume, target, fraction)
                if alternate != fraction:
                    def error(f):
                        th, ch, *_ = sample(hot, volume * f)
                        tc, cc, *_ = sample(cold, volume * (1 - f))
                        wh, wc = f * ch, (1 - f) * cc
                        return abs(wh * (th - target) + wc * (tc - target)) / (wh + wc)

                    if error(alternate) + 1e-9 < error(fraction):
                        return alternate, "residual_balance"
            return fraction, "ordered_list_walk"
        ph, pc = hot[i], cold[j]
        ah = ph.capacity * (ph.temperature - target)
        ac = pc.capacity * (pc.temperature - target)
        mh, mc = min(rh, remaining), min(rc, remaining)
        a = b = 0.0
        if max(ph.temperature, pc.temperature) <= target:
            a = mh
        elif min(ph.temperature, pc.temperature) > target:
            b = mc
        else:
            candidates = []

            def add(x, y):
                if (
                    x >= -tolerance
                    and y >= -tolerance
                    and x <= mh + tolerance
                    and y <= mc + tolerance
                    and x + y <= remaining + tolerance
                ):
                    candidates.append((max(0.0, x), max(0.0, y)))

            if ac:
                for x in (0.0, mh):
                    add(x, (-residual - ah * x) / ac)
            if ah:
                for y in (0.0, mc):
                    add((-residual - ac * y) / ah, y)
            if ah != ac:
                x = (-residual - ac * remaining) / (ah - ac)
                add(x, remaining - x)
            candidates = [(x, y) for x, y in candidates if x + y > tolerance]
            if candidates:
                a, b = max(candidates, key=lambda pair: pair[0] + pair[1])
            elif residual < 0:
                if ah >= ac:
                    a = mh
                else:
                    b = mc
            else:
                if ah <= ac:
                    a = mh
                else:
                    b = mc
        if a + b <= 0:
            raise RuntimeError("Ordered parcel walk made no progress.")
        residual += ah * a + ac * b
        capacity += ph.capacity * a + pc.capacity * b
        used_h += a
        used_c += b
        rh -= a
        rc -= b
        if rh <= tolerance and i + 1 < len(hot):
            i += 1
            rh = hot[i].volume
        if rc <= tolerance and j + 1 < len(cold):
            j += 1
            rc = cold[j].volume
    raise RuntimeError("Ordered parcel walk exceeded its finite parcel bound.")


def mix_profiles(profiles, shares, volume):
    """Mix fixed flow-share prefixes, retaining effective heat capacity."""
    if len(profiles) != len(shares) or not shares or min(shares) <= 0:
        raise ValueError("Positive share required for each contributing inlet.")
    total = sum(shares)
    shares = [s / total for s in shares]
    points = {0.0, volume}
    for pieces, share in zip(profiles, shares):
        accumulated = 0.0
        for p in pieces:
            accumulated += p.volume / share
            if 0 < accumulated < volume:
                points.add(accumulated)
    points = sorted(points)
    indices, remaining = [0] * len(profiles), [p[0].volume for p in profiles]
    result = []
    for a, b in zip(points, points[1:]):
        dv = b - a
        if dv <= volume * 1e-13:
            continue
        cap = energy = proxy = parent_proxy = 0.0
        for k, (pieces, share) in enumerate(zip(profiles, shares)):
            # Boundaries were aligned in output-volume coordinates; each
            # branch contributes one current temperature on this interval.
            while remaining[k] <= volume * 1e-12 and indices[k] + 1 < len(pieces):
                indices[k] += 1
                remaining[k] = pieces[indices[k]].volume
            p = pieces[indices[k]]
            cap += share * p.capacity
            energy += share * p.capacity * p.temperature
            proxy += share * p.proxy_fraction
            parent_proxy += share * p.parent_proxy_fraction
            remaining[k] -= dv * share
        result.append(Piece(dv, energy / cap, cap, proxy, parent_proxy))
    return result


class ListWindow:
    """Read permitted routes; branch only among valid incoming directions.

    Stored downstream water is used before inspecting an upstream parent.
    At a genuine unknown boundary, missing volume is explicitly represented
    by a frozen current-node temperature proxy, never by a detailed fallback.
    Both a potential reach and the actually consumed proxy volume are reported.
    """

    def __init__(self, controller, prior_state, tolerance):
        self.controller, self.wn = controller, controller.wn
        self.prior, self.tolerance = prior_state, tolerance
        self.directions = getattr(self.wn, "_transport_allowed_directions", {})
        self.port_names = {f"V{p}_{n}" for n in controller.order for p in ("H", "C")}
        self.capacity_cache = {}
        self.events = []
        self.paths = []
        self.visits = 0
        self.max_visits = max(64, 4 * len(self.wn.link_name_list))

    def capacity(self, temperature):
        if temperature not in self.capacity_cache:
            self.capacity_cache[temperature] = capacity_density(
                temperature, self.controller.interpolators
            )
        return self.capacity_cache[temperature]

    def allowed(self, name, downstream):
        edge = self.wn.get_link(name)
        orientation = 1 if edge.end_node_name == downstream else -1
        declared = self.directions.get(name, 0)
        if not declared and (
            getattr(edge, "check_valve", False)
            or edge.link_type == "Pump"
            or name in self.port_names
        ):
            declared = 1
        return not declared or declared == orientation

    def proxy(self, volume, node, fallback, reason):
        value = getattr(self.wn.get_node(node), "temperature", None)
        if value is None or not isfinite(float(value)):
            value = fallback
        value = float(value)
        self.events.append(
            dict(kind=reason, node=node, proxy_volume_m3=volume, proxy_temperature_C=value)
        )
        return Piece(
            volume, value, self.capacity(value), 1.0, float(reason == "parent_tmv_boundary")
        )

    def _walk(self, current, node, volume, seen, depth=0):
        fallback = getattr(self.wn.get_node(node), "temperature", None)
        fallback = 20.0 if fallback is None else float(fallback)
        result, remaining = [], volume
        seen = set(seen)
        while remaining > volume * 1e-12:
            if current in seen or self.visits >= self.max_visits or depth > 12:
                reason = "cycle" if current in seen else "profile_visit_limit"
                result.append(self.proxy(remaining, node, fallback, reason))
                break
            if not self.allowed(current, node):
                result.append(self.proxy(remaining, node, fallback, "forbidden_incoming_route"))
                break
            seen.add(current)
            self.visits += 1
            self.paths.append((current, node))
            link = self.wn.get_link(current)
            if link.link_type == "Pump":
                result.append(self.proxy(remaining, node, fallback, "pump_boundary"))
                break
            if getattr(link, "thermal_kind", "") == "boundary":
                temperature = float(link.source_temperature)
                result.append(Piece(remaining, temperature, self.capacity(temperature)))
                break
            packages = getattr(link, "packages", ())
            sequence = (
                packages
                if getattr(link, "start_node_packages", None) == node
                else reversed(packages)
            )
            for package in sequence:
                take = min(remaining, float(package["volume"]))
                if take <= 0:
                    continue
                temperature = float(package["temperature"])
                if not isfinite(temperature):
                    raise ValueError("Nonfinite physical parcel temperature.")
                result.append(Piece(take, temperature, self.capacity(temperature)))
                fallback = temperature
                remaining -= take
                if remaining <= volume * 1e-12:
                    break
            if remaining <= volume * 1e-12:
                break
            upstream = link.start_node_name if node == link.end_node_name else link.end_node_name
            if upstream in self.controller.order:
                result.append(self.proxy(remaining, upstream, fallback, "parent_tmv_boundary"))
                break
            if upstream in self.wn.reservoir_name_list:
                temperature = float(self.wn.get_node(upstream).temperature)
                result.append(Piece(remaining, temperature, self.capacity(temperature)))
                break
            possible, excluded = [], []
            for name in self.wn.get_links_for_node(upstream):
                if name == current:
                    continue
                (possible if self.allowed(name, upstream) else excluded).append(name)
            if excluded:
                self.events.append(
                    dict(kind="excluded_direction_branches", node=upstream, links=excluded)
                )
            immediate_source = (
                len(possible) == 1
                and getattr(self.wn.get_link(possible[0]), "thermal_kind", "") == "boundary"
            )
            if self.prior is not None and not immediate_source:
                other_draws = {}
                for name in self.wn.get_links_for_node(upstream):
                    if name == current:
                        continue
                    edge = self.wn.get_link(name)
                    value = self.prior.link_flow_m3_s.get(name, 0.0)
                    outgoing = value if edge.start_node_name == upstream else -value
                    if outgoing > self.tolerance:
                        other_draws[name] = outgoing
                if other_draws:
                    # These are NOT contributing inlet parcels. They can
                    # nevertheless change front speed in a shared upstream
                    # pipe. Keep the agreed one-pass list rule and flag this
                    # approximation for the comparison, without flow changes.
                    self.events.append(
                        dict(
                            kind="shared_outgoing_draw",
                            node=upstream,
                            other_outgoing_m3_s=other_draws,
                        )
                    )
            if not possible:
                result.append(
                    self.proxy(remaining, upstream, fallback, "no_permitted_incoming_route")
                )
                break
            if len(possible) == 1:
                current, node = possible[0], upstream
                continue
            incoming = {}
            if self.prior is not None:
                for name in possible:
                    edge = self.wn.get_link(name)
                    q = self.prior.link_flow_m3_s.get(name, 0.0)
                    value = q if edge.end_node_name == upstream else -q
                    if value > self.tolerance:
                        incoming[name] = value
            chosen = list(incoming) if incoming else possible
            weights = [incoming[n] for n in chosen] if incoming else [1.0] * len(chosen)
            total = sum(weights)
            shares = [w / total for w in weights]
            self.events.append(
                dict(
                    kind="junction_previous_flow_shares"
                    if incoming
                    else "junction_equal_share_estimate",
                    node=upstream,
                    links=chosen,
                    shares=shares,
                    permitted_candidates=possible,
                )
            )
            profiles = [
                self._walk(name, upstream, remaining * share, seen, depth + 1)
                for name, share in zip(chosen, shares)
            ]
            result.extend(mix_profiles(profiles, shares, remaining))
            break
        # Remove roundoff in total coverage without inventing material volume.
        total = sum(p.volume for p in result)
        if result and abs(total - volume) <= volume * 1e-9:
            result[-1] = replace(result[-1], volume=result[-1].volume + (volume - total))
        return result

    def read(self, pipe, downstream, volume):
        begin_events, begin_paths = len(self.events), len(self.paths)
        pieces = self._walk(pipe, downstream, volume, ())
        events = self.events[begin_events:]
        return pieces, dict(
            events=events,
            path=self.paths[begin_paths:],
            requested_volume_m3=volume,
            sampled_volume_m3=volume,
            coverage=1 - sum(p.volume * p.proxy_fraction for p in pieces) / volume,
            stop_reason=next(
                (e["kind"] for e in events if "proxy_volume_m3" in e), "volume_covered"
            ),
            temperature_span_C=max(p.temperature for p in pieces)
            - min(p.temperature for p in pieces),
        )


def new_statistics():
    return dict(
        algorithm="ordered_volume",
        calls=0,
        last_package_full_hot=0,
        last_package_full_cold=0,
        ordered_list_walk=0,
        heat_balance=0,
        residual_balance=0,
        potential_parent_reaches=0,
        selected_proxy_calls=0,
        selected_proxy_volume_m3=0.0,
        parent_proxy_selected_calls=0,
        shortcut_profile_warnings=0,
        previous_flow_junctions=0,
        equal_share_junctions=0,
        excluded_direction_branches=0,
        shared_outgoing_junctions=0,
        maximum_profile_visits=0,
        wall_s=0.0,
        detailed_fallbacks=0,
        transport_previews=0,
        additional_hydraulic_solves=0,
        by_tmv={},
        examples=[],
    )


class PumpRouteSupport:
    """Cache supply reachability for commanded-zero pumps only.

    Exclude only a route that loses all known supply paths when these pumps
    stop. Ordinary signed directions, real storage tanks and parallel paths
    remain possible. Unknown/unreachable supply components are left alone.
    This is topology interpretation, not hydraulic validation or balancing.
    """

    def __init__(self, controller):
        self.wn = controller.wn
        self.pumps = set(getattr(self.wn, "pump_name_list", ()))
        self.sources = set(getattr(self.wn, "reservoir_name_list", ()))
        self.sources.update(getattr(self.wn, "tank_name_list", ()))
        # Negative prescribed junction injections can also supply water. Keep
        # them reachable rather than assuming every supply is a reservoir.
        for name in getattr(self.wn, "junction_name_list", ()):
            node = self.wn.get_node(name)
            for item in getattr(node, "demand_timeseries_list", ()):
                injection = float(getattr(item, "base_value", 0.0))
                pattern = getattr(getattr(item, "pattern", None), "multipliers", ())
                if injection < 0 or any(injection * float(x) < 0 for x in pattern):
                    self.sources.add(name)
                    break
        directions = getattr(self.wn, "_transport_allowed_directions", {})
        ports = {f"V{p}_{n}" for n in controller.order for p in ("H", "C")}
        self.adj = {}
        for name in self.wn.link_name_list:
            edge = self.wn.get_link(name)
            a = edge.start_node_name
            b = edge.end_node_name
            declared = directions.get(name, 0)
            if not declared and (
                getattr(edge, "check_valve", False) or edge.link_type == "Pump" or name in ports
            ):
                declared = 1
            if declared in (0, 1):
                self.adj.setdefault(a, []).append((b, name))
            if declared in (0, -1):
                self.adj.setdefault(b, []).append((a, name))
        self.stats = dict(
            topology_builds=1,
            reachability_builds=0,
            cache_hits=0,
            excluded_route_visits=0,
            zero_command_signatures=[],
            examples=[],
        )
        self.baseline = self.reach(set())
        self.cache = {(): frozenset()}

    def reach(self, blocked):
        reached = set(self.sources)
        todo = deque(reached)
        while todo:
            for node, link in self.adj.get(todo.popleft(), ()):
                if link in blocked or node in reached:
                    continue
                reached.add(node)
                todo.append(node)
        return reached

    def lost_nodes(self, controller):
        # The TMV hierarchy computes the owning pump's current command before
        # invoking this inlet provider. Missing commands stay unknown/possible.
        commands = getattr(controller, "pump_requests", {})
        blocked = tuple(
            sorted(
                n
                for n, q in commands.items()
                if n in self.pumps and isfinite(float(q)) and float(q) == 0.0
            )
        )
        if blocked in self.cache:
            self.stats["cache_hits"] += 1
            return self.cache[blocked], blocked
        lost = frozenset(self.baseline - self.reach(set(blocked)))
        self.stats["reachability_builds"] += 1
        if len(self.stats["zero_command_signatures"]) < 16:
            self.stats["zero_command_signatures"].append(list(blocked))
        # Keep the permanent empty case plus a bounded number of other states.
        if len(self.cache) >= 9:
            key = next(k for k in self.cache if k)
            del self.cache[key]
        self.cache[blocked] = lost
        return lost, blocked


class CurrentPumpListWindow(ListWindow):
    def __init__(self, controller, prior_state, tolerance):
        super().__init__(controller, prior_state, tolerance)
        support = getattr(controller, "_pump_route_support", None)
        if support is None:
            support = PumpRouteSupport(controller)
            controller._pump_route_support = support
        self.support = support
        self.lost, self.blocked = support.lost_nodes(controller)
        self.exclusions = set()

    def allowed(self, name, downstream):
        if not super().allowed(name, downstream):
            return False
        edge = self.wn.get_link(name)
        upstream = edge.start_node_name if edge.end_node_name == downstream else edge.end_node_name
        excluded = name in self.blocked or upstream in self.lost
        if excluded and name not in self.exclusions:
            self.exclusions.add(name)
            event = dict(
                kind="current_zero_pump_route_excluded",
                link=name,
                upstream=upstream,
                blocked_pumps=list(self.blocked),
            )
            self.events.append(event)
            self.support.stats["excluded_route_visits"] += 1
            if len(self.support.stats["examples"]) < 32:
                self.support.stats["examples"].append(event)
        return not excluded


def _selected_temperature_span(profiles, volume, hot_fraction):
    """Weight the temperature range inside each *selected* prefix by its flow share."""
    span = 0.0
    for port, share in (("H", hot_fraction), ("C", 1.0 - hot_fraction)):
        if share <= 0:
            continue
        remaining = share * volume
        low = high = profiles[port][0].temperature
        for piece in profiles[port]:
            low = min(low, piece.temperature)
            high = max(high, piece.temperature)
            remaining -= piece.volume
            if remaining <= volume * 1e-12:
                break
        span += share * (high - low)
    return span


class OrderedVolumeControl(UpstreamVolumeControl):
    """Read upstream parcels in flow order without moving or heating the water.

    The controller belongs to a single simulation. Each mixer samples both
    inlets for the requested interval, using the current pump commands to
    exclude unavailable routes. Every branch still goes through the hydraulic
    solver. Diagnostics count shortcuts and incomplete sampling separately.
    """

    def __init__(self, controller, *, zero_flow_tolerance_m3_s=2e-8):
        super().__init__(controller, zero_flow_tolerance_m3_s=zero_flow_tolerance_m3_s)
        self.elapsed_s = 0.0
        self.diagnostics = new_statistics()
        self.diagnostics.update(
            algorithm="ordered_volume",
            split_rule="guarded_prefix_balance_with_residual_check",
            refinement_triggers={},
            current_pump_route_support=[],
        )
        controller._pump_route_support = PumpRouteSupport(controller)
        self.diagnostics["current_pump_route_support"].append(controller._pump_route_support.stats)

    def calculate(self, requests, duration_s, *, prior_state=None, commit=True, refine_span_C=None):
        """Compute FCV settings in m³/s and retain the selected inlet temperatures.

        With refinement enabled, return None if the coupled runner should
        divide this interval. A discarded preview never changes the previous
        split or counts as an accepted decision.
        """
        if not isfinite(duration_s) or duration_s < 0:
            raise ValueError("The sampling interval must be finite and nonnegative.")
        stats = self.diagnostics
        started = perf_counter()
        controller = self.controller
        if duration_s <= 0:
            return controller.calculate(requests, commit=commit)
        fractions = {n: controller.previous.get(n, 0.5) for n in controller.order}
        records = {}
        self.last_samples = {}

        def provider(name, total):
            if total <= 0 or controller.modes[name] != "automatic":
                return {}
            volume = total * duration_s
            window = CurrentPumpListWindow(controller, prior_state, self.zero_flow_tolerance_m3_s)
            profiles, metadata = {}, {}
            for port, (pipe, node) in controller.sensors[name].items():
                profiles[port], info = window.read(pipe, node, volume)
                metadata[port] = info
            fraction, path = ordered_split(
                profiles["H"], profiles["C"], volume, controller.targets[name]
            )
            fractions[name] = fraction
            records[name] = (profiles, metadata, volume, path, window.visits)
            return {
                port: sample(profiles[port], volume * (fraction if port == "H" else 1 - fraction))[
                    :2
                ]
                for port in ("H", "C")
            }

        settings, states = controller.calculate(
            requests,
            fractions=fractions,
            inlet_sample_provider=provider,
            commit=commit and refine_span_C is None,
        )
        if refine_span_C is not None:
            reasons = {}
            for name, (profiles, _, volume, path, _) in records.items():
                if path == "heat_balance":
                    reasons[name] = "guard"
                elif path == "residual_balance":
                    reasons[name] = "residual"
                elif (
                    path == "ordered_list_walk"
                    and _selected_temperature_span(profiles, volume, states[name].hot_fraction)
                    >= refine_span_C
                ):
                    reasons[name] = "span"
            if reasons:
                for name, reason in reasons.items():
                    counts = stats["refinement_triggers"].setdefault(
                        name, {"guard": 0, "span": 0, "residual": 0}
                    )
                    counts[reason] += 1
                stats["wall_s"] += perf_counter() - started
                return None
            if commit:
                controller.previous.update({n: state.hot_fraction for n, state in states.items()})
        for name, (profiles, metadata, volume, path, visits) in records.items():
            for port, info in metadata.items():
                self.last_samples[name, port] = info
                s = self.statistics
                s["samples"] += 1
                s["minimum_coverage"] = min(s["minimum_coverage"], info["coverage"])
                if info["coverage"] < 1 - 1e-9:
                    s["capped_samples"] += 1
                    reason = info["stop_reason"]
                    s["caps_by_reason"][reason] = s["caps_by_reason"].get(reason, 0) + 1
                    r = s["capped_ports"].setdefault(
                        name + "/" + port, dict(count=0, minimum_coverage=1.0)
                    )
                    r["count"] += 1
                    r["minimum_coverage"] = min(r["minimum_coverage"], info["coverage"])
            state = states[name]
            f = state.hot_fraction
            h, c = sample(profiles["H"], volume * f), sample(profiles["C"], volume * (1 - f))
            predicted = (f * h[1] * h[0] + (1 - f) * c[1] * c[0]) / (f * h[1] + (1 - f) * c[1])
            states[name] = replace(
                state,
                hot_inlet_T_C=h[0],
                cold_inlet_T_C=c[0],
                predicted_mixed_T_C=predicted,
                temperature_basis="direct_" + path,
            )
            events = [e for info in metadata.values() for e in info["events"]]
            parent = any(e["kind"] == "parent_tmv_boundary" for e in events)
            proxy, parent_proxy = h[2] + c[2], h[3] + c[3]
            target = controller.targets[name]
            flags = set()
            if proxy > volume * 1e-9:
                flags.add("selected_boundary_proxy")
            if parent:
                flags.add("potential_parent_reach")
            if parent_proxy > volume * 1e-9:
                flags.add("selected_parent_proxy_check_control_interval")
            if path == "heat_balance":
                flags.add("shortcut_rejected_by_profile")
            elif path == "residual_balance":
                flags.add("walk_residual_improved")
            previous = sum(e["kind"] == "junction_previous_flow_shares" for e in events)
            equal = sum(e["kind"] == "junction_equal_share_estimate" for e in events)
            excluded = sum(
                len(e.get("links", ()))
                for e in events
                if e["kind"] == "excluded_direction_branches"
            )
            shared = sum(e["kind"] == "shared_outgoing_draw" for e in events)
            if previous:
                flags.add("previous_flow_junction_estimate")
            if equal:
                flags.add("equal_share_junction_estimate")
            if shared:
                flags.add("shared_outgoing_draw_front_timing_estimate")
            stats["calls"] += 1
            stats[path] += 1
            stats["potential_parent_reaches"] += parent
            stats["selected_proxy_calls"] += proxy > volume * 1e-9
            stats["selected_proxy_volume_m3"] += proxy
            stats["parent_proxy_selected_calls"] += parent_proxy > volume * 1e-9
            # A rejected shortcut is counted in heat_balance. No inconsistent
            # shortcut has been taken, so the legacy warning count stays zero.
            stats["previous_flow_junctions"] += previous
            stats["equal_share_junctions"] += equal
            stats["excluded_direction_branches"] += excluded
            stats["shared_outgoing_junctions"] += shared
            stats["maximum_profile_visits"] = max(stats["maximum_profile_visits"], visits)
            per = stats["by_tmv"].setdefault(
                name,
                dict(
                    calls=0,
                    shortcuts=0,
                    list_walks=0,
                    heat_balances=0,
                    residual_balances=0,
                    selected_proxy_calls=0,
                    selected_proxy_volume_m3=0.0,
                    potential_parent_reaches=0,
                ),
            )
            per["calls"] += 1
            per["shortcuts"] += path in {"last_package_full_hot", "last_package_full_cold"}
            per["heat_balances"] += path == "heat_balance"
            per["residual_balances"] += path == "residual_balance"
            per["list_walks"] += path == "ordered_list_walk"
            per["selected_proxy_calls"] += proxy > volume * 1e-9
            per["selected_proxy_volume_m3"] += proxy
            per["potential_parent_reaches"] += parent
            if flags and len(stats["examples"]) < 32:
                row = dict(
                    time_s=self.elapsed_s,
                    name=name,
                    path=path,
                    target_T_C=target,
                    last_hot_T_C=profiles["H"][-1].temperature,
                    last_cold_T_C=profiles["C"][-1].temperature,
                    hot_fraction=f,
                    predicted_mean_T_C=predicted,
                    request_volume_m3=volume,
                    hot_existing_coverage=metadata["H"]["coverage"],
                    cold_existing_coverage=metadata["C"]["coverage"],
                    selected_proxy_volume_m3=proxy,
                    selected_parent_proxy_volume_m3=parent_proxy,
                    flags=";".join(sorted(flags)),
                )
                stats["examples"].append(dict(row, route_events=events))

        if commit:
            self.elapsed_s += duration_s
        stats["wall_s"] += perf_counter() - started
        return settings, states


# ==========================================================================
# Stream moments and single-mixer control
# ==========================================================================


@dataclass(frozen=True)
class StreamMoments:
    volume_m3: float
    capacity_J_K: float
    sensible_energy_J: float
    mean_T_C: float | None


def stream_moments(segments, flow_m3_s, duration_s, *, interpolators=None):
    """Integrate the chronological inlet stream, not the pipe inventory."""
    if not isfinite(flow_m3_s) or flow_m3_s < 0:
        raise ValueError("Stream flow must be finite and nonnegative.")
    if not isfinite(duration_s) or duration_s <= 0:
        raise ValueError("Stream duration must be finite and positive.")
    if flow_m3_s == 0:
        return StreamMoments(0.0, 0.0, 0.0, None)
    segments = tuple(segments)
    if not segments or any(not isfinite(dt) or dt <= 0 or not isfinite(t) for dt, t in segments):
        raise ValueError("A flowing stream needs finite positive-duration segments.")
    elapsed = sum(dt for dt, _ in segments)
    if abs(elapsed - duration_s) > 1e-11 * max(1.0, duration_s):
        raise ValueError("Stream segments must cover exactly the controller interval.")
    capacity = sum(flow_m3_s * dt * capacity_density(t, interpolators) for dt, t in segments)
    energy = sum(flow_m3_s * dt * capacity_density(t, interpolators) * t for dt, t in segments)
    return StreamMoments(flow_m3_s * duration_s, capacity, energy, energy / capacity)


@dataclass(frozen=True)
class IntervalSplit:
    status: str
    hot_fraction: float
    hot_flow_m3_s: float
    cold_flow_m3_s: float
    hot_stream_mean_T_C: float | None
    cold_stream_mean_T_C: float | None
    predicted_interval_mean_T_C: float | None
    target_residual_C: float | None
    preview_evaluations: int


def solve_interval_split(
    preview,
    total_flow_m3_s,
    duration_s,
    target_T_C,
    *,
    previous=0.5,
    interpolators=None,
    tolerance_C=1e-6,
    scan_intervals=16,
    max_iterations=60,
):
    """Find a consistent single-mixer, interval-average split with trial streams.

    preview(fraction) -> (hot_segments, cold_segments), with each flowing port's
    stream covering duration_s under that very trial split. A finite scan brackets
    sign changes without assuming monotonicity, then bisects each bracket.
    Multiple roots select the one nearest previous. This bounded prototype can
    miss roots narrower than its scan: a no-bracket result remains unresolved.
    It does not solve a mixer hierarchy or certify hydraulic feasibility.
    """
    if not all(
        isfinite(x) for x in (total_flow_m3_s, duration_s, target_T_C, previous, tolerance_C)
    ):
        raise ValueError("Controller arguments must be finite.")
    if total_flow_m3_s < 0 or duration_s <= 0 or not 0 <= previous <= 1 or tolerance_C <= 0:
        raise ValueError("Invalid flow, interval, previous fraction or tolerance.")
    for value in (scan_intervals, max_iterations):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("Search limits must be positive integers.")
    if total_flow_m3_s == 0:
        return IntervalSplit("IDLE", previous, 0, 0, None, None, None, None, 0)
    cache = {}

    def trial(fraction):
        if fraction not in cache:
            hot, cold = preview(fraction)
            h = stream_moments(
                hot, total_flow_m3_s * fraction, duration_s, interpolators=interpolators
            )
            c = stream_moments(
                cold, total_flow_m3_s * (1 - fraction), duration_s, interpolators=interpolators
            )
            mean = (h.sensible_energy_J + c.sensible_energy_J) / (h.capacity_J_K + c.capacity_J_K)
            cache[fraction] = (mean - target_T_C, h, c, mean)
        return cache[fraction]

    grid = sorted(set([i / scan_intervals for i in range(scan_intervals + 1)] + [previous]))
    roots, values = [], [(f, trial(f)[0]) for f in grid]
    for f, residual in values:
        if abs(residual) <= tolerance_C:
            roots.append(f)
    for (left, rl), (right, rr) in zip(values, values[1:]):
        if rl * rr >= 0 or min(abs(rl), abs(rr)) <= tolerance_C:
            continue
        for _ in range(max_iterations):
            middle = (left + right) / 2
            rm = trial(middle)[0]
            if abs(rm) <= tolerance_C:
                roots.append(middle)
                break
            if rl * rm <= 0:
                right = middle
            else:
                left, rl = middle, rm
        # An iteration limit or discontinuity is not a converged balance.
    if roots:
        selected = min(roots, key=lambda f: (abs(f - previous), f))
        status = "TARGET_MET_INTERVAL_MEAN"
    else:
        # Retain nominal-port unreachable-target behaviour, explicitly labelled.
        means = [v[3] for v in cache.values()]
        if target_T_C > max(means):
            selected, status = 1.0, "UNREACHABLE_ABOVE_SAMPLED_STREAMS"
        elif target_T_C < min(means):
            selected, status = 0.0, "UNREACHABLE_BELOW_SAMPLED_STREAMS"
        else:
            selected, status = min(values, key=lambda v: abs(v[1]))[0], "UNRESOLVED_NO_BRACKET"
    residual, h, c, mean = trial(selected)
    return IntervalSplit(
        status,
        selected,
        total_flow_m3_s * selected,
        total_flow_m3_s * (1 - selected),
        h.mean_T_C,
        c.mean_T_C,
        mean,
        residual,
        len(cache),
    )


# ==========================================================================
# Finite-interval mixing with trial hydraulics
# ==========================================================================


class StreamCouplingError(RuntimeError):
    def __init__(self, message, diagnostics):
        self.diagnostics = diagnostics
        super().__init__(message)


class FeasibilityIssues(list):
    """Non-blocking hydraulic diagnostics, retained for design assessment.

    Native EPANET warnings/errors control hydraulic recovery and termination.
    The legacy blocking attribute stays empty for older reporting clients.
    """

    def __init__(self, blocking=(), pressure=()):
        self.hydraulic = tuple(blocking)
        self.blocking = ()
        self.pressure = tuple(pressure)
        super().__init__([*self.hydraulic, *self.pressure])


def _stream_relaxation(relaxation, residuals, previous, *, initial, tolerance):
    """Damp growing corrections and sign reversals that fail to shrink.

    A bounded two-cycle can keep the same maximum absolute error forever,
    evading a growth-only check. Compare signed corrections for each active
    automatic mixer. This changes trial fractions only, never acceptance
    tolerances, physical temperatures or the committed water state.
    """
    if previous is None:
        return relaxation, None
    error = max(map(abs, residuals.values()), default=0.0)
    old_error = max(map(abs, previous.values()), default=0.0)
    reason = None
    if error > old_error * 1.1:
        reason = "residual_growth"
    elif any(
        value * previous.get(name, 0.0) < 0
        and abs(value) > tolerance
        and abs(value) >= 0.9 * abs(previous[name])
        for name, value in residuals.items()
    ):
        reason = "nondecaying_sign_reversal"
    if reason is not None:
        # Retain the existing damping floor, without increasing a deliberately
        # smaller user-specified initial relaxation.
        reduced = max(min(0.1, initial), relaxation * 0.5)
        if reduced < relaxation:
            return reduced, reason
    return relaxation, None


def measure_stream_step(controller, context, state, states, duration, *, transport_options):
    """Read-only transport forecast; no thermal evolution or valve changes."""
    nodes = tuple(
        dict.fromkeys(
            [
                controller.wn.get_link(f"V{port}_{name}").start_node_name
                for name in controller.order
                for port in ("H", "C")
            ]
            + list(controller.order)
            + list(state.fixture_requests_m3_s)
        )
    )
    flows, _ = clean_flows(
        controller.wn, state.link_flow_m3_s, transport_options, demands_m3_s=state.node_demand_m3_s
    )
    preview = preview_advection(
        context,
        flows,
        state.node_demand_m3_s,
        duration,
        nodes=nodes,
        options=transport_options,
        prepare=True,
    )
    samples, rows, maximum_temperature_error = {}, [], 0.0
    for name, mixer in states.items():
        moments = {}
        for port in ("H", "C"):
            valve = controller.wn.get_link(f"V{port}_{name}")
            flow = flows[valve.name]
            if flow < 0:
                raise StreamCouplingError(
                    "Reverse flow at a sampled TMV inlet.",
                    dict(time_s=state.time_s, name=valve.name, flow_m3_s=flow),
                )
            moment = stream_moments(
                preview.node_streams[valve.start_node_name],
                flow,
                duration,
                interpolators=context.interpolators,
            )
            moments[port] = moment
            if moment.volume_m3:
                samples.setdefault(name, {})[port] = (
                    moment.mean_T_C,
                    moment.capacity_J_K / moment.volume_m3,
                )
        capacity = sum(m.capacity_J_K for m in moments.values())
        delivered = stream_moments(
            preview.node_streams[name],
            flows[f"VH_{name}"] + flows[f"VC_{name}"],
            duration,
            interpolators=context.interpolators,
        )
        # Keep the incoming-port balance and actual mixed-stream mean
        # separate when temperature-dependent properties are used.
        port_mean = (
            sum(m.sensible_energy_J for m in moments.values()) / capacity if capacity else None
        )
        hot = moments["H"].mean_T_C
        cold = moments["C"].mean_T_C
        endpoint_hot = mixer.hot_endpoint_T_C
        endpoint_cold = mixer.cold_endpoint_T_C
        h = endpoint_hot if hot is None else hot
        c = endpoint_cold if cold is None else cold
        # The controller sets requested flows; EPANET returns achieved flows.
        # Use the same sampled stream moments for both balances so their
        # difference isolates hydraulic delivery, not a temperature front.
        hc = (
            moments["H"].capacity_J_K / moments["H"].volume_m3
            if moments["H"].volume_m3
            else capacity_density(h, context.interpolators)
        )
        cc = (
            moments["C"].capacity_J_K / moments["C"].volume_m3
            if moments["C"].volume_m3
            else capacity_density(c, context.interpolators)
        )
        requested_capacity = mixer.hot_setting_m3_s * hc + mixer.cold_setting_m3_s * cc
        requested_mean = (
            (mixer.hot_setting_m3_s * hc * h + mixer.cold_setting_m3_s * cc * c)
            / requested_capacity
            if requested_capacity > 0
            else None
        )
        requested_residual = (
            requested_mean - mixer.target_T_C
            if requested_mean is not None and mixer.mode == "automatic"
            else None
        )
        hydraulic_offset = (
            port_mean - requested_mean
            if port_mean is not None and requested_mean is not None
            else None
        )
        in_range = (
            mixer.mode == "automatic"
            and capacity > 0
            and requested_capacity > 0
            and min(h, c) <= mixer.target_T_C <= max(h, c)
        )
        resolution_limited = False
        required_hot = required_cold = None
        if in_range:
            ideal = hot_fraction(
                h,
                c,
                mixer.target_T_C,
                previous=mixer.hot_fraction,
                hot_capacity=hc,
                cold_capacity=cc,
            )
            total = mixer.requested_flow_m3_s
            required_hot, required_cold = total * ideal, total * (1 - ideal)
            resolved = resolve_port_fraction(
                ideal, total, transport_options.zero_flow_tolerance_m3_s
            )
            resolution_limited = resolved != ideal
        # A target requiring an inlet below the existing flow-resolution floor
        # is not exactly controllable in this numerical model. Keep its actual
        # residual visible, without demanding an impossible temperature root.
        reachable = in_range and not resolution_limited
        residual = abs(port_mean - mixer.target_T_C) if reachable else 0.0
        maximum_temperature_error = max(maximum_temperature_error, residual)
        mixed_stream = preview.node_streams[name]
        rows.append(
            dict(
                name=name,
                start_time_s=state.time_s,
                duration_s=duration,
                hot_endpoint_T_C=endpoint_hot,
                cold_endpoint_T_C=endpoint_cold,
                hot_stream_mean_T_C=hot,
                cold_stream_mean_T_C=cold,
                inlet_balance_mean_T_C=port_mean,
                requested_inlet_balance_mean_T_C=requested_mean,
                requested_split_target_residual_C=requested_residual,
                hydraulic_delivery_temperature_offset_C=hydraulic_offset,
                hot_requested_m3_s=mixer.hot_setting_m3_s,
                cold_requested_m3_s=mixer.cold_setting_m3_s,
                hot_flow_delivery_error_m3_s=flows[f"VH_{name}"] - mixer.hot_setting_m3_s,
                cold_flow_delivery_error_m3_s=flows[f"VC_{name}"] - mixer.cold_setting_m3_s,
                mixed_stream_mean_T_C=delivered.mean_T_C,
                mixed_stream_min_T_C=min(t for _, t in mixed_stream) if capacity else None,
                mixed_stream_max_T_C=max(t for _, t in mixed_stream) if capacity else None,
                target_T_C=mixer.target_T_C,
                target_reachable=reachable,
                target_in_inlet_range=in_range,
                flow_resolution_limited=resolution_limited,
                port_flow_resolution_m3_s=transport_options.zero_flow_tolerance_m3_s,
                required_hot_flow_m3_s=required_hot,
                required_cold_flow_m3_s=required_cold,
                target_residual_C=(
                    port_mean - mixer.target_T_C if capacity and mixer.mode == "automatic" else None
                ),
                outside_half_degree_s=(
                    sum(dt for dt, t in mixed_stream if abs(t - mixer.target_T_C) > 0.5)
                    if capacity and mixer.mode == "automatic"
                    else None
                ),
                hot_actual_m3_s=flows[f"VH_{name}"],
                cold_actual_m3_s=flows[f"VC_{name}"],
                status=(
                    "IDLE"
                    if not capacity
                    else "FORCED_MODE"
                    if mixer.mode != "automatic"
                    else "FLOW_RESOLUTION_LIMIT"
                    if resolution_limited
                    else "TARGET_REACHABLE"
                    if reachable
                    else "UNREACHABLE_TARGET"
                ),
            )
        )
    return samples, rows, maximum_temperature_error, preview


def solve_stream_step(
    controller, hydraulic, context, requests, duration, *, transport_options, options, feasibility
):
    """Predict all port streams together; iterate hierarchy and achieved flows.

    Iterate the requested split against sampled streams. Achieved-temperature
    error caused by native flow delivery is retained as a separate diagnostic:
    repeating an unchanged requested split cannot remove it. No native failure,
    temperature field, convergence tolerance or flow request is repaired here.
    """
    started = perf_counter()
    _, seed = controller.calculate(requests, commit=False)
    fractions = {
        name: (
            controller.previous.get(name, state.hot_fraction)
            if state.mode == "automatic"
            else state.hot_fraction
        )
        for name, state in seed.items()
    }
    samples, previous_residuals = {}, None
    relaxation = options.tmv_stream_relaxation
    relaxation_reductions = 0
    trace = []
    for iteration in range(1, options.tmv_stream_max_iterations + 1):
        settings, states = controller.calculate(
            requests, inlet_samples=samples, fractions=fractions, commit=False
        )
        recoveries_before = len(hydraulic.recovery_events)
        references_before = len(hydraulic.reference_events)
        try:
            state = hydraulic.solve_checked(
                settings, pump_requests_m3_s=controller.pump_requests, feasibility=feasibility
            )
        except HydraulicConvergenceError as error:
            error.diagnostics["stream_controller_iteration"] = iteration
            error.diagnostics["completed_stream_iteration_trace"] = trace
            error.diagnostics["requested_tmv_states"] = {n: asdict(v) for n, v in states.items()}
            error.diagnostics["circulation_control"] = controller.pump_controls.copy()
            raise
        issues, *_ = feasibility(state, settings)
        for event in hydraulic.reference_events[references_before:]:
            event["stream_controller_iteration"] = iteration
            event["flow_check_issues"] = list(issues)
            if "original_failure" in event:
                event["original_failure"]["diagnostics"]["requested_tmv_states"] = {
                    n: asdict(v) for n, v in states.items()
                }
                event["original_failure"]["diagnostics"]["circulation_control"] = (
                    controller.pump_controls.copy()
                )
        for event in hydraulic.recovery_events[recoveries_before:]:
            event["stream_controller_iteration"] = iteration
            event["original_failure"]["diagnostics"]["requested_tmv_states"] = {
                n: asdict(v) for n, v in states.items()
            }
            event["original_failure"]["diagnostics"]["circulation_control"] = (
                controller.pump_controls.copy()
            )
            event["physical_check_issues"] = list(issues)
            event["outcome"] = "CONVERGED_WITH_DIAGNOSTICS" if issues else "CONVERGED_FEASIBLE"
        # Extra flow/head/continuity diagnostics cannot veto an EPANET result.
        # Transport and temperature-controller convergence remain separate.
        samples, rows, maximum_temperature_error, preview = measure_stream_step(
            controller, context, state, states, duration, transport_options=transport_options
        )
        maximum_requested_temperature_error = max(
            (abs(r["requested_split_target_residual_C"]) for r in rows if r["target_reachable"]),
            default=0.0,
        )
        maximum_hydraulic_offset = max(
            (
                abs(r["hydraulic_delivery_temperature_offset_C"])
                for r in rows
                if r["hydraulic_delivery_temperature_offset_C"] is not None
            ),
            default=0.0,
        )
        _, proposed = controller.calculate(requests, inlet_samples=samples, commit=False)
        residuals = {
            n: proposed[n].hot_fraction - fractions[n]
            for n in fractions
            if states[n].mode == "automatic" and states[n].requested_flow_m3_s > 0
        }
        error = max(map(abs, residuals.values()), default=0.0)
        relaxation, damping_reason = _stream_relaxation(
            relaxation,
            residuals,
            previous_residuals,
            initial=options.tmv_stream_relaxation,
            tolerance=options.tmv_stream_fraction_tolerance,
        )
        relaxation_reductions += damping_reason is not None
        worst_temperature = max(
            (r for r in rows if r["target_reachable"]),
            key=lambda r: abs(r["target_residual_C"]),
            default=None,
        )
        trace.append(
            dict(
                iteration=iteration,
                maximum_fraction_residual=error,
                pressure_issues=list(getattr(issues, "pressure", ())),
                maximum_reachable_target_error_C=maximum_temperature_error,
                maximum_requested_split_target_error_C=maximum_requested_temperature_error,
                maximum_hydraulic_delivery_temperature_offset_C=maximum_hydraulic_offset,
                worst_fraction_tmv=max(residuals, key=lambda n: abs(residuals[n]), default=None),
                worst_temperature_tmv=worst_temperature["name"] if worst_temperature else None,
                fraction_residuals=residuals,
                applied_hot_fractions={n: states[n].hot_fraction for n in residuals},
                proposed_hot_fractions={n: proposed[n].hot_fraction for n in residuals},
                relaxation=relaxation,
                damping_reason=damping_reason,
            )
        )
        if (
            error <= options.tmv_stream_fraction_tolerance
            and maximum_requested_temperature_error <= options.tmv_stream_temperature_tolerance_C
        ):
            settings, states = controller.calculate(
                requests, inlet_samples=samples, fractions=fractions, commit=True
            )
            return (
                state,
                settings,
                states,
                dict(
                    native_solves=iteration,
                    previews=iteration,
                    iterations=iteration,
                    elapsed_s=perf_counter() - started,
                    maximum_fraction_residual=error,
                    maximum_reachable_target_error_C=maximum_temperature_error,
                    maximum_requested_split_target_error_C=maximum_requested_temperature_error,
                    maximum_hydraulic_delivery_temperature_offset_C=maximum_hydraulic_offset,
                    convergence_basis="requested_split_stream_fixed_point",
                    achieved_target_within_controller_tolerance=(
                        maximum_temperature_error <= options.tmv_stream_temperature_tolerance_C
                    ),
                    final_relaxation=relaxation,
                    relaxation_reductions=relaxation_reductions,
                    pressure_issues=list(getattr(issues, "pressure", ())),
                    rows=rows,
                    preview=preview,
                ),
            )
        for name in fractions:
            wanted = proposed[name].hot_fraction
            fractions[name] = (
                wanted
                if wanted in (0.0, 1.0)
                else fractions[name] + relaxation * (wanted - fractions[name])
            )
        previous_residuals = residuals
    raise StreamCouplingError(
        f"Interval-stream controller did not converge at {hydraulic.time_s} s after {len(trace)} trials.",
        dict(
            status="UNRESOLVED_STREAM_CONTROLLER",
            time_s=hydraulic.time_s,
            iteration_trace=trace,
            final_streams=rows,
        ),
    )


# ==========================================================================
# Hybrid control and fallback criteria
# ==========================================================================


def guard_volume_step(sampler, states, state, prior_state, *, temperature_span_C):
    controller = sampler.controller
    wn = controller.wn
    tolerance = sampler.zero_flow_tolerance_m3_s
    reasons, ports = set(), set()
    if prior_state is not None:
        for pump, request in state.pump_requests_m3_s.items():
            old = prior_state.pump_requests_m3_s.get(pump, 0.0)
            if (request > tolerance) != (old > tolerance):
                reasons.add("pump_switch")
    for (name, port), record in sampler.last_samples.items():
        mixer = states[name]
        if mixer.mode != "automatic" or mixer.requested_flow_m3_s <= tolerance:
            continue

        def flag(reason):
            reasons.add(reason)
            ports.add(name + "/" + port)

        if record["coverage"] < 1 - 1e-9:
            flag("sampling_cap")
        if record["temperature_span_C"] > temperature_span_C:
            flag("temperature_front")
        valve = "V" + port + "_" + name
        if direction_flow(wn, valve, state.link_flow_m3_s[valve]) <= tolerance:
            continue
        pipe, node = controller.sensors[name][port]
        _, current = sample_window(
            wn,
            pipe,
            node,
            record["requested_volume_m3"],
            interpolators=controller.interpolators,
            mixer_nodes=controller.order,
            prior_state=state,
            zero_flow_tolerance_m3_s=tolerance,
            strict_directions=True,
        )
        if current["path"] != record["path"]:
            flag("route_change")
        if current["coverage"] < 1 - 1e-9:
            flag("sampling_cap")
        if current["temperature_span_C"] > temperature_span_C:
            flag("temperature_front")
        for link_name, downstream in current["path"]:
            link = wn.get_link(link_name)
            q = direction_flow(wn, link_name, state.link_flow_m3_s[link_name])
            incoming = q if link.end_node_name == downstream else -q
            if incoming <= tolerance:
                flag("route_change")
            upstream = (
                link.start_node_name if downstream == link.end_node_name else link.end_node_name
            )
            # A finite-volume walk along one path cannot represent simultaneous
            # mixing or competing draws at its upstream junction. The full
            # transport preview handles both, without arbitrary branch choice.
            for other in wn.get_links_for_node(upstream):
                if other == link_name:
                    continue
                edge = wn.get_link(other)
                flow = direction_flow(wn, other, state.link_flow_m3_s[other])
                outgoing = flow if edge.start_node_name == upstream else -flow
                if outgoing > tolerance and not current["source_boundary_reached"]:
                    flag("branching_flow")
    return dict(reasons=sorted(reasons), affected_ports=sorted(ports))


def solve_hybrid_step(
    sampler,
    hydraulic,
    context,
    requests,
    duration,
    *,
    prior_state,
    transport_options,
    options,
    feasibility,
):
    """One guarded fast trial, or the existing converged stream calculation.

    Neither selection nor fallback moves real parcels, merges them, integrates
    heat or advances time. Controller memory commits only after acceptance.
    """
    started = perf_counter()
    settings, states = sampler.calculate(requests, duration, prior_state=prior_state, commit=False)
    recoveries_before = len(hydraulic.recovery_events)
    references_before = len(hydraulic.reference_events)
    state = hydraulic.solve_checked(
        settings, pump_requests_m3_s=sampler.controller.pump_requests, feasibility=feasibility
    )
    issues, *_ = feasibility(state, settings)
    for event in hydraulic.recovery_events[recoveries_before:]:
        event["hybrid_fast_trial"] = True
        event["original_failure"]["diagnostics"]["requested_tmv_states"] = {
            n: asdict(s) for n, s in states.items()
        }
        event["original_failure"]["diagnostics"]["circulation_control"] = (
            sampler.controller.pump_controls.copy()
        )
        event["physical_check_issues"] = list(issues)
        event["outcome"] = "CONVERGED_WITH_DIAGNOSTICS" if issues else "CONVERGED_FEASIBLE"
    for event in hydraulic.reference_events[references_before:]:
        event["hybrid_fast_trial"] = True
        event["flow_check_issues"] = list(issues)
    selection = guard_volume_step(
        sampler,
        states,
        state,
        prior_state,
        temperature_span_C=options.tmv_hybrid_temperature_span_C,
    )
    record = None
    if selection["reasons"] and duration:
        stream_started = perf_counter()
        try:
            state, settings, states, record = solve_stream_step(
                sampler.controller,
                hydraulic,
                context,
                requests,
                duration,
                transport_options=transport_options,
                options=options,
                feasibility=feasibility,
            )
            record["native_solves"] += 1  # Include the rejected fast hydraulic trial.
        except StreamCouplingError as error:
            # A controller fixed point may fail even with valid hydraulics.
            # This explicit approximate path is never used to bypass failed
            # continuity, insufficient capacity, or an unknown exception.
            if error.diagnostics.get("status") != "UNRESOLVED_STREAM_CONTROLLER":
                raise
            trace = error.diagnostics["iteration_trace"]
            failed_stream_wall_s = perf_counter() - stream_started
            for correction in range(1, 5):
                route_state = state
                settings, states = sampler.calculate(
                    requests, duration, prior_state=route_state, commit=False
                )
                state = hydraulic.solve_checked(
                    settings,
                    pump_requests_m3_s=sampler.controller.pump_requests,
                    feasibility=feasibility,
                )
                checked, *_ = feasibility(state, settings)
                # Hydraulic diagnostics are recorded by the coupled runner;
                # native errors still propagate from solve_checked().
                corrected = guard_volume_step(
                    sampler,
                    states,
                    state,
                    route_state,
                    temperature_span_C=options.tmv_hybrid_temperature_span_C,
                )
                if not {"route_change", "pump_switch"} & set(corrected["reasons"]):
                    break
            else:
                raise StreamCouplingError(
                    "Approximate fallback could not establish consistent routes.",
                    dict(status="UNRESOLVED_HYBRID_ROUTING", time_s=hydraulic.time_s, **corrected),
                )
            sampler.controller.previous.update({n: s.hot_fraction for n, s in states.items()})
            states = {
                n: replace(s, temperature_basis="hybrid_approximate_fast_fallback")
                for n, s in states.items()
            }
            selection["stream_failure_diagnostics"] = error.diagnostics
            selection.update(
                approximate_fast_fallback=True,
                route_correction_solves=correction,
                unresolved_stream_iterations=len(trace),
                approximate_guard_reasons=corrected["reasons"],
            )
            selection["reasons"] = sorted(set(selection["reasons"]) | {"stream_nonconvergence"})
            record = dict(
                native_solves=1 + len(trace) + correction,
                previews=len(trace),
                iterations=len(trace),
                elapsed_s=failed_stream_wall_s,
                rows=[],
                preview=None,
                maximum_reachable_target_error_C=trace[-1]["maximum_reachable_target_error_C"],
            )
    else:
        # Preserve the selected sampled temperatures/fractions without a second
        # hierarchy pass or committing a speculative previous valve position.
        sampler.controller.previous.update({n: s.hot_fraction for n, s in states.items()})
        states = {
            n: replace(s, temperature_basis="hybrid_upstream_volume" if duration else "endpoint")
            for n, s in states.items()
        }
    selection.update(used_stream_fallback=record is not None, elapsed_s=perf_counter() - started)
    return state, settings, states, record, selection
