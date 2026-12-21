"""Accumulate fixed-location exposure and transported histories without modifying the solver."""

from __future__ import annotations

import csv
import gzip
import heapq
import json
from bisect import bisect_right
from math import isfinite, log10, ulp
from pathlib import Path
from time import perf_counter

import numpy as np

# ==========================================================================
# Temperature response and transported histories
# ==========================================================================

HISTORY = "indicator_history"
ZERO = ((0.0, 0.0, 0.0, 0.0),)  # distribution s, source s, distribution LR, full LR
DOMAINS = {"cold_water_distribution", "hot_water_distribution", "production", "circulation_return"}
DISTRIBUTION = {"cold_water_distribution", "hot_water_distribution"}


def load_indicator_file(path, output_dir=None):
    path = Path(path)
    settings = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(settings.get("domains"), str):
        with (path.parent / settings["domains"]).open(newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        if len({r["ID"] for r in rows}) != len(rows):
            raise ValueError("Duplicate IDs in indicator domain file.")
        settings["domains"] = {r["ID"]: r["domain"] for r in rows}
    if output_dir is not None:
        settings["output_dir"] = str(output_dir)
    return settings


def ctmi(temperature, cardinal):
    """Normalised Rosso CTMI; no growth magnitude and no negative exposure."""
    low, optimum, high = map(float, cardinal)
    if not all(map(isfinite, (low, optimum, high))) or not low < optimum < high:
        raise ValueError("CTMI requires finite Tmin < Topt < Tmax.")
    # The Rosso shape also requires the optimum in the upper half of its interval.
    if optimum <= (low + high) / 2:
        raise ValueError("CTMI requires Topt > (Tmin + Tmax)/2 for a bounded response.")
    t = float(temperature)
    if not isfinite(t):
        raise ValueError("Nonfinite indicator temperature.")
    if t <= low or t >= high:
        return 0.0
    value = (
        (t - high)
        * (t - low) ** 2
        / (
            (optimum - low)
            * ((optimum - low) * (t - optimum) - (optimum - high) * (optimum + low - 2 * t))
        )
    )
    if not -1e-12 <= value <= 1 + 1e-12:
        raise ValueError("Invalid CTMI response; check the cardinal temperatures.")
    return min(1.0, max(0.0, value))


def inactivation_rate(temperature, settings):
    """Log10/s: zero below evidence range; constant cap above its upper end.

    A log-rate interpolation between supplied observations is a modelling choice,
    not a fitted mechanistic model. Rates and supported temperature range are inputs.
    """
    t = float(temperature)
    points = settings["temperature_C"]
    rates = settings["log10_per_s"]
    if t < points[0]:
        return 0.0
    if t >= points[-1]:
        return float(rates[-1])
    i = bisect_right(points, t) - 1
    f = (t - points[i]) / (points[i + 1] - points[i])
    return 10 ** ((1 - f) * log10(rates[i]) + f * log10(rates[i + 1]))


def envelope(histories):
    """Preserve four governing *rows*, including their paired LR and reference.

    A bounded envelope is associative under union. Never assemble a row by taking
    independent extrema of its four columns. Exact ties select lexicographically.
    """
    rows = sorted(set(row for history in histories for row in history))
    if not rows:
        return ZERO
    selected = (
        min(rows, key=lambda r: (r[0], r)),
        max(rows, key=lambda r: (r[0], r)),
        min(rows, key=lambda r: (r[1], r)),
        max(rows, key=lambda r: (r[1], r)),
    )
    return tuple(sorted(set(selected)))


def merge_package_histories(packages):
    return envelope(p.get(HISTORY, ZERO) for p in packages if p["volume"] > 0)


def increment(history, exposure, log_reduction, in_distribution):
    return tuple(
        (d + exposure, s + exposure, ld + log_reduction * in_distribution, lf + log_reduction)
        for d, s, ld, lf in history
    )


def reset_distribution(history):
    return envelope([tuple((0.0, s, ld, lf) for d, s, ld, lf in history)])


def validate_settings(settings, physical_ids):
    s = dict(settings)
    allowed = {
        "enabled",
        "wall_cardinal_C",
        "bulk_cardinal_C",
        "inactivation",
        "domains",
        "reset_outlets",
        "output_dir",
        "record_pipe_history",
        "parameter_basis",
        "include_heaters_in_length",
        "cold_source_reference_C",
        "hot_tlrp_limit_log10_per_day",
        "fixed_location_temperature",
        "surface_bins_per_C",
    }
    if s.get("fixed_location_temperature", "link_bulk") not in ("link_bulk", "inner_surface"):
        raise ValueError("Choose link_bulk or inner_surface for fixed_location_temperature.")
    bins = s.get("surface_bins_per_C", 0)
    if type(bins) is not int or bins < 0:
        raise ValueError("surface_bins_per_C must be a non-negative integer.")
    if bins and (s.get("fixed_location_temperature") != "inner_surface" or not s.get("output_dir")):
        raise ValueError("Surface distributions require inner_surface and an output_dir.")
    limit = s.get("hot_tlrp_limit_log10_per_day")
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, (int, float))
        or not isfinite(limit) or limit <= 0
    ):
        raise ValueError("Hot distribution screening needs a positive finite limit in log10/day.")
    if set(s) - allowed:
        raise ValueError(f"Unknown indicator settings: {sorted(set(s) - allowed)}")
    for key in ("wall_cardinal_C", "bulk_cardinal_C"):
        ctmi(0, s[key])
    ia = s["inactivation"]
    xs, ys = ia["temperature_C"], ia["log10_per_s"]
    if (
        len(xs) != len(ys)
        or len(xs) < 2
        or not all(isfinite(x) for x in xs)
        or any(b <= a for a, b in zip(xs, xs[1:]))
        or not all(isfinite(y) and y > 0 for y in ys)
        or any(b < a for a, b in zip(ys, ys[1:]))
    ):
        raise ValueError(
            "Inactivation requires increasing temperatures and positive nondecreasing rates."
        )
    if ia.get("above_range", "cap") != "cap":
        raise ValueError("Use the explicit conservative above_range=cap convention.")
    if set(s["domains"]) != set(physical_ids):
        raise ValueError("Indicator domains must classify every physical pipe/heater exactly once.")
    if set(s["domains"].values()) - DOMAINS:
        raise ValueError("Unknown indicator functional domain.")
    if set(s.get("reset_outlets", {})) - set(physical_ids):
        raise ValueError("Reset outlet references an unknown physical element.")
    return s


def screened_hot_peak(exposure, fixed_treatment, domains, duration_s, daily_limit):
    """Return the maximum eligible TWPE and its link at this reporting time.

    Use fixed-location TLRP accumulated since the start of the assessment.
    The strict limit scales with elapsed days. No mean rate exists at time
    zero. An empty eligible set is different from zero exposure.
    """
    if daily_limit is None or duration_s <= 0:
        return None, None
    cutoff = daily_limit * (duration_s / 86400.0)
    eligible = (
        key for key in exposure
        if domains[key] == "hot_water_distribution" and fixed_treatment[key] < cutoff
    )
    leader = max(eligible, key=exposure.get, default=None)
    return (exposure[leader], leader) if leader is not None else (None, None)


def surface_rates(pipe, cardinal, treatment):
    """Average the two response rates over the wetted area of one link.

    Within a cylindrical link the area fractions equal the volume fractions.
    Apply each nonlinear response before weighting. Ideal heaters have no
    separate pipe material and retain their prescribed temperature.
    """
    parcels = pipe.packages
    if pipe.thermal_kind == "heater" or len(parcels) == 1:
        t = pipe.temperature if pipe.thermal_kind == "heater" else parcels[0]["temperature_s_in"]
        return ctmi(t, cardinal), inactivation_rate(t, treatment)

    exposure = reduction = 0.0
    for parcel in parcels:
        t = parcel["temperature_s_in"]
        weight = parcel["volume"] / pipe.volume
        exposure += weight * ctmi(t, cardinal)
        reduction += weight * inactivation_rate(t, treatment)
    return exposure, reduction


class SurfaceDuration:
    """Record area-weighted exposure time per link and temperature interval.

    The bin means preserve the first temperature moment. Recording is passive.
    Initial bounds cover common water temperatures and expand without clipping.
    """

    def __init__(self, links, bins_per_C):
        self.ids = tuple(links)
        self.kinds = tuple(p.thermal_kind for p in links.values())
        self.scale = bins_per_C
        self.first = 0
        self.seconds = np.zeros((len(links), 100 * self.scale + 1), dtype=np.float64)
        self.offset = np.zeros_like(self.seconds)
        self.intervals = 0
        self.contacts = None

    def capture(self, links):
        """Freeze interval-start contacts before any merge, transport or reversal."""
        contacts = []
        for row, pipe in enumerate(links.values()):
            parcels = pipe.packages
            if pipe.thermal_kind == "heater":
                contacts.append((row, pipe.temperature, 1.0))
            elif len(parcels) == 1:
                contacts.append((row, parcels[0]["temperature_s_in"], 1.0))
            else:
                for p in parcels:
                    contacts.append((row, p["temperature_s_in"], p["volume"] / pipe.volume))
        self.contacts = contacts

    def commit(self, dt):
        """Add one accepted interval, even when several contacts share a bin."""
        if self.contacts is None or dt <= 0 or not isfinite(dt):
            raise ValueError("Missing temperature contacts or invalid accepted duration.")
        if self.contacts:
            row, temp, area = np.asarray(self.contacts, dtype=float).T
            row = row.astype(np.intp)
            cells = np.floor(temp * self.scale).astype(np.intp)
            # Respect half-open intervals at floating-point bin boundaries.
            cells -= (temp < cells / self.scale)
            cells += (temp >= (cells + 1) / self.scale)
            before = max(0, self.first - int(cells.min()))
            after = max(0, int(cells.max()) + 1 - self.first - self.seconds.shape[1])
            if before or after:
                pad = ((0, 0), (before, after))
                self.seconds = np.pad(self.seconds, pad)
                self.offset = np.pad(self.offset, pad)
                self.first -= before
            weights = dt * area
            index = (row, cells - self.first)
            np.add.at(self.seconds, index, weights)
            np.add.at(self.offset, index, weights * (temp - cells / self.scale))
        self.intervals += 1
        self.contacts = None

    def save(self, directory, duration, complete):
        """Write once at finalisation. Each link covers the elapsed simulation time."""
        edges = (self.first + np.arange(self.seconds.shape[1] + 1)) / self.scale
        mean = np.zeros_like(self.offset)
        np.divide(self.offset, self.seconds, out=mean, where=self.seconds > 0)
        mean += edges[:-1]
        # Keep values on their original side of a discontinuity after rounding.
        np.clip(mean, edges[:-1], np.nextafter(edges[1:], edges[:-1]), out=mean)
        error = float(np.abs(self.seconds.sum(axis=1) - duration).max(initial=0))
        if complete and (not np.isfinite(error) or error > max(1e-7, 1e-9 * duration)):
            raise ValueError(f"Incomplete wetted-area duration totals. Largest error {error} s.")
        target = Path(directory) / "surface_duration.npz"
        temporary = target.with_suffix(".npz.tmp")
        with temporary.open("wb") as f:
            np.savez_compressed(
                f, schema="THAPPS_surface_duration_v1", link_id=np.asarray(self.ids, dtype=str),
                thermal_kind=np.asarray(self.kinds, dtype=str), bins_per_C=self.scale,
                edges_C=edges, seconds=self.seconds, mean_C=mean, duration_s=duration,
                complete=bool(complete), accepted_intervals=self.intervals,
            )
        temporary.replace(target)
        return dict(file=target.name, bins_per_C=self.scale, accepted_intervals=self.intervals,
                    maximum_time_error_s=error, bytes=target.stat().st_size)


def reweight_surface(path, response):
    """Return per-link integrals for a temperature-only NumPy response.

    Weights are seconds of contact averaged over the wetted area. Evaluation
    at each occupied bin mean is approximate for nonlinear responses.
    """
    with np.load(path, allow_pickle=False) as data:
        if str(data["schema"]) != "THAPPS_surface_duration_v1" or not bool(data["complete"]):
            raise ValueError("A complete THAPPS surface distribution is required.")
        seconds, means, edges = data["seconds"], data["mean_C"], data["edges_C"]
        names, duration = data["link_id"].tolist(), float(data["duration_s"])
        if (len(set(names)) != len(names) or seconds.shape != (len(names), len(edges) - 1)
                or means.shape != seconds.shape or not np.all(np.diff(edges) > 0)
                or not np.all(np.isfinite(seconds)) or np.any(seconds < 0)
                or not np.all((means >= edges[:-1]) & (means < edges[1:]))
                or not np.allclose(seconds.sum(axis=1), duration, rtol=1e-9, atol=1e-7)):
            raise ValueError("Invalid surface duration file.")
        i, j = np.nonzero(seconds)
        values = np.asarray(response(means[i, j]), dtype=float)
        if values.shape != i.shape or not np.isfinite(values).all():
            raise ValueError("The response must return one finite value per temperature.")
        totals = np.bincount(i, weights=seconds[i, j] * values, minlength=len(names))
        return dict(zip(names, totals.tolist()))


class IndicatorTracker:
    """Bounded-memory report-grid totals, maps and paired history diagnostics."""

    def __init__(self, ctx, settings):
        self.ctx = ctx
        self.links = {n: p for n, p in ctx.wn.pipes() if p.thermal_kind in {"pipe", "heater"}}
        from .inputs import resolve_group_resets

        settings = resolve_group_resets(settings, self.links)
        self.settings = validate_settings(settings, self.links)
        self.cold_source_reference_C = float(
            settings.get("cold_source_reference_C", ctx.source_temperature)
        )
        if not isfinite(self.cold_source_reference_C):
            raise ValueError("Cold-water warming requires a finite fixed source reference.")
        self.domains = self.settings["domains"]
        for n, node in self.settings.get("reset_outlets", {}).items():
            if node not in {self.links[n].start_node_name, self.links[n].end_node_name}:
                raise ValueError(f"{n}: reset node is not a link endpoint.")
        resolution = self.settings.get("surface_bins_per_C", 0)
        self.surface_duration = SurfaceDuration(self.links, resolution) if resolution else None
        self.use_surface = self.settings.get("fixed_location_temperature") == "inner_surface"
        if self.use_surface:
            self.bulk_proxy_twpe = dict.fromkeys(self.links, 0.0)
            self.bulk_proxy_tlrp = dict.fromkeys(self.links, 0.0)
            self.pending_proxy = {}
            self._capture_surface()
        self.twpe = dict.fromkeys(self.links, 0.0)
        self.tlrp_location = dict.fromkeys(self.links, 0.0)
        self.tlrp_location_first_max = dict.fromkeys(self.links, 0.0)
        self.temperature_max = {n: (float(p.temperature), 0) for n, p in self.links.items()}
        self.age_max = {n: (0.0, 0) for n in self.links}
        self.cold_max = {
            n: (float("-inf"), None)
            for n in self.links
            if self.domains[n] == "cold_water_distribution"
        }
        self.bulk_peaks = {n: {"D": None, "src": None} for n in self.links}
        self.global_peaks = {"D": None, "src": None}
        self.domain_peaks = {domain: {"D": None, "src": None} for domain in DOMAINS}
        self.heater_energy = {}
        self.energy = dict(
            E_H_advective_J=0.0,
            E_H_thermostat_J=0.0,
            Q_r_in_J=0.0,
            Q_r_out_J=0.0,
            E_pump_net_J=0.0,
            thermal_boundary_exchange_J=0.0,
            maximum_heat_balance_residual_J=0.0,
            heat_exchange_ledger_residual_J=0.0,
        )
        self.time_s = 0.0
        self.radial_reversals = {}
        self.reversal_count = 0
        self.reversal_file = None
        self.reports = 0
        self.wall_s = 0.0
        self.event_count = 0
        self.age_wall_s = 0.0
        self.age_events = 0
        self.closed = False
        self.directory = Path(settings["output_dir"]) if settings.get("output_dir") else None
        self.series = None
        self.pipe_history = None
        if self.directory:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.series = (self.directory / "indicator_timeseries.csv").open(
                "w", newline="", encoding="utf-8"
            )
            self.series_writer = csv.writer(self.series)
            self.series_writer.writerow(
                [
                    "time_s",
                    "E_ext_J",
                    "Q_r_gross_J",
                    "T_CW_max_C",
                    "Delta_T_CW_max_K",
                    "TWPE_D_max_s",
                    "TWPE_PPS_max_s",
                    "TWBE_D_max_s",
                    "TWBE_src_max_s",
                    "TWPE_cold_max_s",
                    "TWPE_hot_max_s",
                    "TWBE_cold_max_s",
                    "TWBE_hot_max_s",
                    "TWBE_src_cold_max_s",
                    "TWBE_src_hot_max_s",
                    "TLRP_location_max_log10",
                    "TWPE_hot_screened_max_s",
                ]
            )
            if settings.get("record_pipe_history", False):
                self.pipe_history = gzip.open(
                    self.directory / "bulk_history.csv.gz", "wt", newline="", encoding="utf-8"
                )
                self.pipe_writer = csv.writer(self.pipe_history)
                self.pipe_writer.writerow(
                    [
                        "time_s",
                        "ID",
                        "D_min_s",
                        "D_max_s",
                        "src_min_s",
                        "src_max_s",
                        "src_at_D_max_s",
                        "LR_D_at_D_max",
                        "LR_full_at_D_max",
                        "D_at_src_max_s",
                        "LR_D_at_src_max",
                        "LR_full_at_src_max",
                    ]
                )
        for p in self.links.values():
            for package in p.packages:
                package[HISTORY] = ZERO
                package["water_age_s"] = 0.0
        self.parameter_record = {
            k: v for k, v in self.settings.items() if k not in {"domains", "output_dir"}
        }
        self.parameter_record["cold_source_reference_C"] = self.cold_source_reference_C

    def _capture_surface(self):
        """Keep fixed rates before the next flow update can merge or reverse parcels."""
        cardinal = self.settings["wall_cardinal_C"]
        treatment = self.settings["inactivation"]
        if self.surface_duration is not None:
            self.surface_duration.capture(self.links)
        self.start_surface = {
            name: surface_rates(pipe, cardinal, treatment) for name, pipe in self.links.items()
        }

    def begin_interval(self, flows, demands, dt, routing, options):
        started = perf_counter()
        self.pending_twpe = {}
        self.pending_tlrp_location = {}
        for name, p in self.links.items():
            exposure = ctmi(p.temperature, self.settings["wall_cardinal_C"])
            treatment = inactivation_rate(p.temperature, self.settings["inactivation"])
            if self.use_surface:
                # Retain the original link-mean proxy for a matched comparison.
                self.pending_proxy[name] = exposure * dt, treatment * dt
                exposure, treatment = self.start_surface[name]
            self.pending_twpe[name] = exposure * dt
            self.pending_tlrp_location[name] = treatment * dt
            for package in p.packages:
                t = package["temperature"]
                package[HISTORY] = increment(
                    package.get(HISTORY, ZERO),
                    ctmi(t, self.settings["bulk_cardinal_C"]) * dt,
                    inactivation_rate(t, self.settings["inactivation"]) * dt,
                    self.domains[name] in DISTRIBUTION,
                )
        self.plan, self.last_events = advect_histories(self, flows, dt, routing, options)
        age_started = perf_counter()
        self.age_plan, self.last_age_events = advect_histories(
            self, flows, dt, routing, options, mode="age"
        )
        self.age_wall_s += perf_counter() - age_started
        self.age_events += self.last_age_events
        self.age_duration = dt
        self.event_count += self.last_events
        self.wall_s += perf_counter() - started

    def apply_plan(self):
        """Map passive front intervals to unchanged thermal parcel partitions."""
        started = perf_counter()
        for name, segments in self.plan.items():
            pipe = self.links[name]
            # Independent sums can place the same front a few floating-point
            # units apart. A spurious sliver would carry an entire history.
            # Compare coincident endpoints only, without filtering parcels.
            roundoff = 8 * ulp(pipe.volume)
            pos = 0
            remaining = segments[0][0]
            for package in pipe.packages:
                volume = package["volume"]
                contributors = []
                while volume > 0 and pos < len(segments):
                    take = min(volume, remaining)
                    if take > 0:
                        contributors.append(segments[pos][1])
                    if abs(volume - remaining) <= roundoff:
                        volume = remaining = 0.0
                    else:
                        volume -= take
                        remaining -= take
                    if remaining <= 0:
                        pos += 1
                        if pos < len(segments):
                            remaining = segments[pos][0]
                if volume > 1e-15 + pipe.volume * 1e-9:
                    raise RuntimeError(f"{name}: history and thermal transport volumes disagree.")
                package[HISTORY] = envelope(contributors)
        age_started = perf_counter()
        for name, pipe in self.links.items():
            if name not in self.age_plan:
                for package in pipe.packages:
                    package["water_age_s"] = package.get("water_age_s", 0.0) + self.age_duration
                continue
            segments = self.age_plan[name]
            pos = 0
            remaining = segments[0][0]
            for package in pipe.packages:
                todo = package["volume"]
                total = 0.0
                while todo > 0 and pos < len(segments):
                    size, (near, far) = segments[pos]
                    take = min(todo, remaining)
                    if take > 0:
                        offset = size - remaining
                        total += take * (near + (far - near) * (offset + take / 2) / size)
                    todo -= take
                    remaining -= take
                    if remaining <= 0:
                        pos += 1
                        if pos < len(segments):
                            remaining = segments[pos][0]
                if todo > 1e-15 + pipe.volume * 1e-9:
                    raise RuntimeError("Age and thermal parcel volumes disagree.")
                package["water_age_s"] = total / package["volume"]
        self.age_wall_s += perf_counter() - age_started
        self.wall_s += perf_counter() - started

    def record_radial_reversal(self, name, accumulated_J, increment_J):
        """Retain the equal amounts of gain and loss hidden in a net report."""
        if self.directory and self.links[name].thermal_kind != "heater":
            overlap = min(abs(accumulated_J), abs(increment_J))
            self.radial_reversals[name] = self.radial_reversals.get(name, 0.0) + overlap

    def end_interval(self, summary, state, dt, *, end_time_s=None):
        from .properties import get_property

        energy = dict(self.energy)
        # Use the model's committed integrated heat, including thermostat work at
        # zero draw. Ideal heater intrinsic radial losses are not modelled.
        from .inputs import heater_group

        for name, value in summary.heater_heat_J.items():
            group = heater_group(name)
            self.heater_energy[group] = self.heater_energy.get(group, 0.0) + value
        all_heater = sum(summary.heater_heat_J.values())
        advective = getattr(summary, "advective_heater_heat_J", None)
        advective = sum(advective.values()) if advective is not None else 0.0
        energy["E_H_advective_J"] += advective
        energy["E_H_thermostat_J"] += all_heater - advective
        for name, e in summary.radial_heat_out_J.items():
            if self.links[name].thermal_kind == "heater":
                continue
            energy["Q_r_in_J"] += max(0.0, -e)
            energy["Q_r_out_J"] += max(0.0, e)
        for name, p in self.ctx.wn.pumps():
            q = state.link_flow_m3_s[name]
            head = state.node_head_m[p.end_node_name] - state.node_head_m[p.start_node_name]
            rho = get_property(p.temperature, "w_rho", self.ctx.interpolators)
            energy["E_pump_net_J"] += rho * self.ctx.gravity * q * head * dt
        energy["thermal_boundary_exchange_J"] += summary.boundary_heat_J
        energy["maximum_heat_balance_residual_J"] = max(
            energy["maximum_heat_balance_residual_J"], summary.maximum_heat_balance_residual_J
        )
        if hasattr(summary, "net_heat_J"):
            energy["heat_exchange_ledger_residual_J"] += (
                sum(summary.net_heat_J.values())
                + sum(summary.radial_heat_out_J.values())
                - (all_heater - advective)
                - summary.boundary_heat_J
            )
        self.energy = energy
        for name, value in getattr(self, "pending_twpe", {}).items():
            self.twpe[name] += value
        self.pending_twpe = {}
        # Use the exact native endpoint after the last fractional interval.
        end = self.time_s + dt if end_time_s is None else end_time_s
        for name, value in getattr(self, "pending_tlrp_location", {}).items():
            self.tlrp_location[name] += value
            if value > 0:
                self.tlrp_location_first_max[name] = end
        self.pending_tlrp_location = {}
        if self.use_surface:
            started = perf_counter()
            for name, (exposure, reduction) in self.pending_proxy.items():
                self.bulk_proxy_twpe[name] += exposure
                self.bulk_proxy_tlrp[name] += reduction
            self.pending_proxy.clear()
            if self.surface_duration is not None:
                self.surface_duration.commit(dt)
            # This accepted endpoint is the next interval's starting state.
            self._capture_surface()
            self.wall_s += perf_counter() - started
        self.time_s = end

    @staticmethod
    def paired(row, name, time):
        d, s, ld, lf = row
        return dict(
            ID=name,
            time_s=time,
            TWBE_D_s=d,
            TWBE_src_s=s,
            TLRP_D_log10=ld,
            TLRP_full_log10=lf,
            TLRP_outside_D_log10=lf - ld,
            discarded_pre_reference_exposure_s=s - d,
        )

    def sample(self, time):
        started = perf_counter()
        self.reports += 1
        if self.radial_reversals:
            if self.reversal_file is None:
                self.reversal_file = (self.directory / "radial_reversals.csv").open(
                    "w", newline="", encoding="utf-8"
                )
                self.reversal_writer = csv.writer(self.reversal_file)
                self.reversal_writer.writerow(("time_s", "ID", "each_direction_J"))
            for name, amount in self.radial_reversals.items():
                self.reversal_writer.writerow((time, name, amount))
                self.reversal_count += 1
            self.radial_reversals.clear()
        for name, pipe in self.links.items():
            if pipe.temperature > self.temperature_max[name][0]:
                self.temperature_max[name] = (float(pipe.temperature), time)
            age = sum(p["volume"] * p.get("water_age_s", 0.0) for p in pipe.packages) / pipe.volume
            if age > self.age_max[name][0]:
                self.age_max[name] = (age, time)
            if name in self.cold_max and pipe.temperature > self.cold_max[name][0]:
                self.cold_max[name] = (float(pipe.temperature), time)
            rows = envelope(p.get(HISTORY, ZERO) for p in pipe.packages)
            dmin = min(rows, key=lambda r: r[0])
            dmax = max(rows, key=lambda r: r[0])
            smin = min(rows, key=lambda r: r[1])
            smax = max(rows, key=lambda r: r[1])
            for ref, row, key in [("D", dmax, "TWBE_D_s"), ("src", smax, "TWBE_src_s")]:
                rec = self.paired(row, name, time)
                # Lower bounds belong to this same link and report instant.
                # They are not independent minima searched over the simulation.
                rec["TWBE_D_min_at_peak_s"] = dmin[0]
                rec["TWBE_src_min_at_peak_s"] = smin[1]
                rec["minimum_D_history_at_peak"] = self.paired(dmin, name, time)
                rec["minimum_src_history_at_peak"] = self.paired(smin, name, time)
                previous = self.bulk_peaks[name][ref]
                if previous is None or rec[key] > previous[key]:
                    self.bulk_peaks[name][ref] = rec
                previous = self.global_peaks[ref]
                if previous is None or rec[key] > previous[key]:
                    self.global_peaks[ref] = rec
                domain = self.domains[name]
                previous = self.domain_peaks[domain][ref]
                if previous is None or rec[key] > previous[key]:
                    self.domain_peaks[domain][ref] = rec
            if self.pipe_history:
                self.pipe_writer.writerow(
                    [
                        time,
                        name,
                        dmin[0],
                        dmax[0],
                        smin[1],
                        smax[1],
                        dmax[1],
                        dmax[2],
                        dmax[3],
                        smax[0],
                        smax[2],
                        smax[3],
                    ]
                )
        snap = self.summary()
        if self.series:
            self.series_writer.writerow(
                [
                    time,
                    snap["E_ext_J"],
                    snap["Q_r_gross_J"],
                    snap["T_CW_max_C"],
                    snap["Delta_T_CW_max_K"],
                    snap["TWPE_D_max_s"],
                    snap["TWPE_PPS_max_s"],
                    snap["TWBE_D_max_s"],
                    snap["TWBE_src_max_s"],
                    snap["TWPE_cold_max_s"],
                    snap["TWPE_hot_max_s"],
                    snap["TWBE_cold_max_s"],
                    snap["TWBE_hot_max_s"],
                    snap["TWBE_src_cold_max_s"],
                    snap["TWBE_src_hot_max_s"],
                    snap["TLRP_location_max_log10"],
                    snap["TWPE_hot_screened_max_s"],
                ]
            )
            if self.reports % 120 == 0:
                self.series.flush()
        self.wall_s += perf_counter() - started

    def summary(self):
        limit = self.settings.get("hot_tlrp_limit_log10_per_day")
        screened, screened_id = screened_hot_peak(
            self.twpe, self.tlrp_location, self.domains, self.time_s, limit
        )
        dist = {n: v for n, v in self.twpe.items() if self.domains[n] in DISTRIBUTION}
        d = max(dist, key=dist.get) if dist else None
        p = max(self.twpe, key=self.twpe.get) if self.twpe else None
        wall_by_domain = {}
        for domain in DOMAINS:
            values = {n: v for n, v in self.twpe.items() if self.domains[n] == domain}
            leader = max(values, key=values.get) if values else None
            wall_by_domain[domain] = dict(ID=leader, TWPE_s=values[leader] if leader else None)
        bulk_by_domain = {domain: dict(peaks) for domain, peaks in self.domain_peaks.items()}
        split = {}
        for label, domain in [
            ("cold", "cold_water_distribution"),
            ("hot", "hot_water_distribution"),
        ]:
            for ref, prefix, key in [
                ("D", "TWBE_", "TWBE_D_s"),
                ("src", "TWBE_src_", "TWBE_src_s"),
            ]:
                peak = bulk_by_domain[domain][ref]
                split[prefix + label + "_max_s"] = peak[key] if peak else None
                split[prefix + label + "_max_ID"] = peak["ID"] if peak else None
        location = (
            max(self.tlrp_location, key=self.tlrp_location.get) if self.tlrp_location else None
        )
        cold = {n: v for n, v in self.cold_max.items() if isfinite(v[0])}
        c = max(cold, key=lambda n: cold[n][0]) if cold else None
        length = {k: 0.0 for k in DOMAINS}
        for name, pipe in self.links.items():
            if pipe.thermal_kind == "heater" and not self.settings.get(
                "include_heaters_in_length", False
            ):
                continue
            length[self.domains[name]] += pipe.length
        eh = self.energy["E_H_advective_J"] + self.energy["E_H_thermostat_J"]
        basis = (
            "Wetted inner surface at the start of each accepted coupled interval. "
            "Rates are averaged over contact area. Ideal heaters use their setpoint."
            if self.use_surface else
            "Fixed-link bulk temperature at the start of each accepted coupled interval."
        )
        return dict(
            schema="THAPPS_indicators_v5" if self.use_surface else "THAPPS_indicators_v4",
            heater_groups=getattr(self.ctx, "heater_groups", []),
            E_H_by_heater_group_J=dict(self.heater_energy),
            duration_s=self.time_s,
            report_frames=self.reports,
            **self.energy,
            E_H_J=eh,
            E_ext_J=eh + self.energy["Q_r_in_J"] + self.energy["E_pump_net_J"],
            Q_r_gross_J=self.energy["Q_r_in_J"] + self.energy["Q_r_out_J"],
            L_sum_D_m=sum(length[k] for k in DISTRIBUTION),
            L_sum_PPS_m=sum(length.values()),
            length_by_domain_m=length,
            T_CW_max_C=(self.cold_max[c][0] if c else None),
            cold_source_reference_C=self.cold_source_reference_C,
            Delta_T_CW_max_K=(
                max(0.0, self.cold_max[c][0] - self.cold_source_reference_C) if c else None
            ),
            T_CW_max_location=dict(ID=c, time_s=self.cold_max[c][1]) if c else None,
            TWPE_D_max_s=dist[d] if d else None,
            TWPE_D_max_ID=d,
            TWPE_PPS_max_s=self.twpe[p] if p else None,
            TWPE_PPS_max_ID=p,
            TWPE_cold_max_s=wall_by_domain["cold_water_distribution"]["TWPE_s"],
            TWPE_cold_max_ID=wall_by_domain["cold_water_distribution"]["ID"],
            TWPE_hot_max_s=wall_by_domain["hot_water_distribution"]["TWPE_s"],
            TWPE_hot_max_ID=wall_by_domain["hot_water_distribution"]["ID"],
            TWPE_hot_screened_max_s=screened,
            TWPE_hot_screened_max_ID=screened_id,
            TWPE_by_domain=wall_by_domain,
            **split,
            TWBE_by_domain=bulk_by_domain,
            TLRP_location_max_log10=self.tlrp_location[location] if location else None,
            TLRP_location_max_ID=location,
            TLRP_location_first_max_time_s=self.tlrp_location_first_max[location]
            if location
            else None,
            TWPE_basis=basis,
            TLRP_location_basis=basis,
            headline_indicator_keys=[
                "E_ext_J",
                "Q_r_gross_J",
                "L_sum_D_m",
                "TWPE_cold_max_s",
                "TWPE_hot_screened_max_s" if limit is not None else "TWPE_hot_max_s",
            ],
            bulk_history_role="diagnostic exposure and paired treatment histories",
            temperature_peak_role="diagnostic only; excluded from headline indicator/radar set",
            TWBE_D_max_s=self.global_peaks["D"]["TWBE_D_s"] if self.global_peaks["D"] else 0.0,
            TWBE_src_max_s=self.global_peaks["src"]["TWBE_src_s"]
            if self.global_peaks["src"]
            else 0.0,
            governing_bulk_histories=self.global_peaks,
            indicator_wall_s=self.wall_s,
            passive_history_front_events=self.event_count,
            age_transport_front_events=self.age_events,
            age_transport_wall_s=self.age_wall_s,
            age_basis="Source-relative elapsed seconds; affine front transport and flow/volume mixing; zero initial age; no heater reset; parcel merging conserves volume-mean age",
            integration="Exposure at each accepted coupled interval start, including mixer refinement, followed by history transport. Heat integration steps do not resample exposure.",
            initial_history="zero at assessment start; temperature-only warm seed does not invent prior exposure",
            radial_gross_basis="sum of per-link gains and losses over committed coupled intervals",
            radial_reversal_rows=self.reversal_count,
            parameters=self.parameter_record,
        )

    def finish(self, complete=True, error=None):
        if self.closed:
            return self.final
        self.closed = True
        if self.series:
            self.series.close()
        if self.reversal_file:
            self.reversal_file.close()
        if self.pipe_history:
            self.pipe_history.close()
        self.final = dict(self.summary(), complete=bool(complete), error=error)
        if self.directory:
            if self.surface_duration is not None:
                self.final["surface_duration"] = self.surface_duration.save(
                    self.directory, self.time_s, complete
                )
            (self.directory / "indicator_summary.json").write_text(
                json.dumps(self.final, indent=2, allow_nan=False), encoding="utf-8"
            )
            fields = [
                "ID",
                "domain",
                "length_m",
                "internal_diameter_m",
                "TWPE_s",
                "T_CW_max_C",
                "Delta_T_CW_max_K",
                "T_CW_max_time_s",
                "T_max_C",
                "T_max_time_s",
                "water_age_mean_max_s",
                "water_age_mean_max_time_s",
                "water_age_mean_final_s",
                "thermal_kind",
                "TLRP_location_log10",
                "TLRP_location_first_max_time_s",
            ]
            if self.use_surface:
                fields.extend(["TWPE_bulk_proxy_s", "TLRP_location_bulk_proxy_log10"])
            for ref in ["D", "src"]:
                fields.extend(
                    f"{ref}_peak_{k}"
                    for k in [
                        "time_s",
                        "TWBE_D_s",
                        "TWBE_src_s",
                        "TWBE_D_min_at_peak_s",
                        "TWBE_src_min_at_peak_s",
                        "TLRP_D_log10",
                        "TLRP_full_log10",
                    ]
                )
            with (self.directory / "indicator_pipe_map.csv").open(
                "w", newline="", encoding="utf-8"
            ) as f:
                writer = csv.DictWriter(f, fields)
                writer.writeheader()
                for name, pipe in self.links.items():
                    temp, time = self.cold_max.get(name, (None, None))
                    row = dict(
                        ID=name,
                        domain=self.domains[name],
                        length_m=pipe.length,
                        internal_diameter_m=pipe.diameter,
                        TWPE_s=self.twpe[name],
                        T_CW_max_C=temp,
                        T_max_C=self.temperature_max[name][0],
                        T_max_time_s=self.temperature_max[name][1],
                        water_age_mean_max_s=self.age_max[name][0],
                        water_age_mean_max_time_s=self.age_max[name][1],
                        water_age_mean_final_s=sum(
                            p["volume"] * p.get("water_age_s", 0.0) for p in pipe.packages
                        )
                        / pipe.volume,
                        thermal_kind=pipe.thermal_kind,
                        TLRP_location_log10=self.tlrp_location[name],
                        TLRP_location_first_max_time_s=self.tlrp_location_first_max[name],
                        Delta_T_CW_max_K=max(0.0, temp - self.cold_source_reference_C)
                        if temp is not None
                        else None,
                        T_CW_max_time_s=time,
                    )
                    if self.use_surface:
                        row["TWPE_bulk_proxy_s"] = self.bulk_proxy_twpe[name]
                        row["TLRP_location_bulk_proxy_log10"] = self.bulk_proxy_tlrp[name]
                    for ref in ["D", "src"]:
                        for k, v in (self.bulk_peaks[name][ref] or {}).items():
                            if f"{ref}_peak_{k}" in fields:
                                row[f"{ref}_peak_{k}"] = v
                    writer.writerow(row)
        return self.final


def advect_histories(tracker, flows, duration, routing, options, *, mode="history"):
    """Passive sequential fronts on the identical physical volumes and flows.

    This planner handles equal-temperature but different-history fronts, reversals,
    junction splitting, loops, short multi-pipe transits and directional resets.
    It never changes temperatures, hydraulic state or thermal parcel partitions.
    """
    from .temperature import _arrival_at, _front_time, _retained_inflow, _retained_original

    age_mode = mode == "age"
    if mode not in {"history", "age"}:
        raise ValueError("Unknown passive transport mode.")
    wn = tracker.ctx.wn
    order, incoming, outgoing, sources = routing
    rank = {n: i for i, n in enumerate(order)}
    active = {n: wn.get_link(n) for n, q in flows.items() if q}
    endpoints = {
        n: (p.start_node_name, p.end_node_name)
        if flows[n] > 0
        else (p.end_node_name, p.start_node_name)
        for n, p in active.items()
    }
    physical = {n: p for n, p in active.items() if n in tracker.links}
    values = {}
    histories = {}
    node_histories = {n: [] for n in order}
    events = []
    seq = 0
    old = {}
    transit = {}
    planned = {}
    resets = tracker.settings.get("reset_outlets", {})

    def reset(name, h, old=False):
        if age_mode:
            if old:
                return h
            a, b = h
            return (a + (1 - b) * transit[name], b)
        return reset_distribution(h) if resets.get(name) == endpoints[name][1] else h

    def stored(package):
        return (package.get("water_age_s", 0.0), 1.0) if age_mode else package.get(HISTORY, ZERO)

    def mixed(name):
        if name in sources:
            return (0.0, 0.0) if age_mode else ZERO
        if not age_mode:
            return envelope(values[n] for n in incoming[name])
        q = sum(abs(flows[n]) for n in incoming[name])
        return (
            tuple(sum(abs(flows[n]) * values[n][k] for n in incoming[name]) / q for k in [0, 1])
            if q
            else (0.0, 1.0)
        )

    def append(h, time, value):
        if h and h[-1][1] == value:
            return
        if h and h[-1][0] == time:
            h[-1] = (time, value)
        else:
            h.append((time, value))

    def schedule(name, time, h, carry=0.0):
        nonlocal seq
        if time > duration:
            return
        if seq >= options.max_transport_events:
            raise RuntimeError("Passive history front-event limit reached.")
        heapq.heappush(events, (time, seq, name, h, carry))
        seq += 1

    for name, pipe in physical.items():
        packages = [p.copy() for p in pipe.packages]
        if pipe.start_node_packages != endpoints[name][0]:
            packages.reverse()
        old[name] = packages
        transit[name] = pipe.volume / abs(flows[name])
        chronological = list(reversed(packages))
        value = reset(name, stored(chronological[0]), old=True)
        values[name] = value
        histories[name] = [(0.0, value)]
        elapsed = 0.0
        previous = value
        for p in chronological:
            h = reset(name, stored(p), old=True)
            if h != previous:
                schedule(name, elapsed, h)
            elapsed += p["volume"] / abs(flows[name])
            previous = h
        planned[name] = previous

    def propagate(affected, time, initialise=False):
        queue = [rank[n] for n in affected]
        heapq.heapify(queue)
        queued = set(queue)
        while queue:
            i = heapq.heappop(queue)
            name = order[i]
            value = mixed(name)
            h = node_histories[name]
            if not initialise and h and h[-1][1] == value:
                continue
            append(h, time, value)
            for n in outgoing[name]:
                if n in physical:
                    output = reset(n, value)
                    if planned[n] != output:
                        carry = 0.0 if initialise else affected[name]
                        arrival, error = _front_time(time, transit[n], carry)
                        schedule(n, arrival, output, error)
                        planned[n] = output
                else:
                    values[n] = value
                    append(histories.setdefault(n, []), time, value)
                    target = endpoints[n][1]
                    downstream = rank[target]
                    if not initialise:
                        _arrival_at(affected, target, affected[name])
                    if not initialise and downstream not in queued:
                        heapq.heappush(queue, downstream)
                        queued.add(downstream)

    propagate(order, 0.0, True)
    while events:
        time = events[0][0]
        affected = {}
        while events and events[0][0] == time:
            _, _, name, value, carry = heapq.heappop(events)
            values[name] = value
            append(histories[name], time, value)
            _arrival_at(affected, endpoints[name][1], carry)
        propagate(affected, time)

    plan = {}
    for name, pipe in physical.items():
        q = abs(flows[name])
        # Stored inlet history is before reset; the boundary is crossed only at
        # the final heater outlet, not when its stored water enters the heater.
        inlet = node_histories[endpoints[name][0]]
        out = []
        for dt, h in _retained_inflow(inlet, transit[name], duration, timed=age_mode):
            if age_mode:
                (a, b), u0, u1 = h
                h = (a + duration + (b - 1) * u1, a + duration + (b - 1) * u0)
            out.append((q * dt, h))
        for take, p in _retained_original(old[name], pipe.volume, q * duration):
            if age_mode:
                h = (p.get("water_age_s", 0.0) + duration,) * 2
            else:
                h = p.get(HISTORY, ZERO)
            out.append((take, h))
        correction = pipe.volume - sum(v for v, _ in out)
        if abs(correction) > 1e-15 + pipe.volume * 1e-9:
            raise RuntimeError(f"{name}: passive volume mismatch.")
        j = max(range(len(out)), key=lambda i: out[i][0])
        out[j] = (out[j][0] + correction, out[j][1])
        plan[name] = out
    return plan, seq
