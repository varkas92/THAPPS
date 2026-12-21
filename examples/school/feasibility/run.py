"""Run the School circulation-only, maximum-hot and maximum-cold loads."""

import argparse
import csv
import json
import math
import sys
from collections import Counter, deque
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, process_time
from zipfile import ZIP_DEFLATED, ZipFile

CHECKS = Path(__file__).resolve().parent
REPOSITORY = CHECKS.parents[2]
if str(REPOSITORY) not in sys.path:
    sys.path.insert(0, str(REPOSITORY))


from examples.school import config as cfg
from examples.school.config import CASES, PHASES
from examples.school.config import CHECK_SECONDS as DURATION
from examples.school.school_example_utilities.cases import (
    format_parcel_counts,
    parcel_counts,
    prepare_case,
    write_link_report,
)

PROGRESS_INTERVAL_S = 20


def worker_peak_mib():
    """Process high-water mark so far, including earlier phases on this worker."""
    try:
        if sys.platform == "win32":
            import ctypes as ct
            from ctypes.wintypes import DWORD, HANDLE

            class Counters(ct.Structure):
                _fields_ = [("cb", DWORD), ("faults", DWORD)] + [
                    (name, ct.c_size_t)
                    for name in (
                        "peak_ws",
                        "ws",
                        "peak_paged",
                        "paged",
                        "peak_nonpaged",
                        "nonpaged",
                        "pagefile",
                        "peak_pagefile",
                    )
                ]

            counter = Counters()
            counter.cb = ct.sizeof(counter)
            current = ct.WinDLL("kernel32").GetCurrentProcess
            current.restype = HANDLE
            read = ct.WinDLL("psapi").GetProcessMemoryInfo
            read.argtypes = [HANDLE, ct.POINTER(Counters), DWORD]
            if read(current(), ct.byref(counter), counter.cb):
                return counter.peak_ws / 2**20
            return None
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (
            2**20 if sys.platform == "darwin" else 1024
        )
    except (ImportError, AttributeError, OSError):
        return None


def write(path, data):
    path.write_text(json.dumps(data, indent=2, default=str, allow_nan=False), encoding="utf-8")


def save_csv(path, rows, header=None):
    if rows or header:
        with path.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=header or list(rows[0]))
            w.writeheader()
            w.writerows(rows)


def new_stat():
    return dict(
        minimum=None,
        maximum=None,
        minimum_time_s=None,
        maximum_time_s=None,
        samples=0,
        violations=0,
    )


def stat_update(s, value, t, violation=False):
    if not math.isfinite(value):
        raise ValueError("Non-finite native result")
    s["samples"] += 1
    s["violations"] += int(violation)
    if s["minimum"] is None or value < s["minimum"]:
        s["minimum"] = value
        s["minimum_time_s"] = t
    if s["maximum"] is None or value > s["maximum"]:
        s["maximum"] = value
        s["maximum_time_s"] = t


def format_time(seconds):
    if seconds is None:
        return "pending"
    h, m_s = divmod(max(0, int(seconds + 0.5)), 3600)
    m, s = divmod(m_s, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def format_progress(data, age_s=None):
    t = data["time_s"]
    limit = data["duration_s"]
    rate = data["recent_sim_s_per_wall_s"]
    rate_text = f"{rate:.2f} sim s/wall s" if rate is not None else "speed pending"
    age = "" if age_s is None else f"; update age {age_s:.0f} s"
    return (
        f"{data['case']} {data['scenario']}: {t}/{limit} s ({100 * t / limit:.1f}%); "
        f"elapsed {format_time(data['elapsed_wall_s'])}; {format_parcel_counts(data)}; "
        f"{rate_text}; phase ETA {format_time(data['phase_eta_s'])}{age}"
    )


class RunProgress:
    def __init__(self, folder, case, mode, duration):
        self.folder = folder
        self.case = case
        self.mode = mode
        self.duration = duration
        self.started = monotonic()
        self.last_print = None
        self.samples = deque(maxlen=6)

    def emit(self, obs, t):
        elapsed = monotonic() - self.started
        if (
            self.last_print is not None
            and t != self.duration
            and elapsed - self.last_print < PROGRESS_INTERVAL_S
        ):
            return
        self.last_print = elapsed
        self.samples.append((t, elapsed))
        t0, e0 = self.samples[0]
        recent = (t - t0) / (elapsed - e0) if elapsed > e0 and t > t0 else None
        eta = 0.0 if t == self.duration else (self.duration - t) / recent if recent else None
        payload = dict(
            case=self.case,
            scenario=self.mode,
            time_s=t,
            duration_s=self.duration,
            elapsed_wall_s=elapsed,
            **parcel_counts(obs.network),
            recent_sim_s_per_wall_s=recent,
            phase_eta_s=eta,
            updated_utc=datetime.now(timezone.utc).isoformat(),
        )
        print(format_progress(payload), flush=True)
        try:
            temp = self.folder / "phase_progress.tmp"
            write(temp, payload)
            temp.replace(self.folder / "phase_progress.json")
        except OSError:
            # Live monitoring must not interrupt a solve or its result export.
            pass


def design_load(inputs, fixtures, phase, duration):
    """Use the workbook design flows and targets for the three school loads."""
    design = inputs.patterns.loc[:, fixtures]
    first = design.iloc[0]
    if (first <= 0).any() or not design.eq(first, axis="columns").all().all():
        raise ValueError(
            "The simultaneous design check needs one positive, constant flow per demand "
            "point. Use the assessment workflow for time-varying draws."
        )
    flows = {name: float(q) * 60000 for name, q in first.items()}
    modes = inputs.valves["mode"].to_dict()
    if phase in {"max_hot", "max_cold"}:
        for tap in (name for name in fixtures if name.startswith("B")):
            key = "TMV_" + tap
            if key not in modes or tuple(inputs.valves.at[key, "supplies"]) != (tap,):
                raise ValueError(f"Expected an individual mixer {key} supplying {tap}.")
            if phase == "max_cold":
                modes[key] = "full_cold"

    # Apply the selected protocol to a copy. Preserve the pump programme.
    schedule = inputs.patterns.copy()
    if phase == "circulation_only":
        schedule.loc[:, fixtures] = 0.0
    # Include the phase endpoint even for a shortened design check.
    schedule = schedule.loc[schedule.index <= duration].copy()
    if duration not in schedule.index:
        schedule.loc[float(duration)] = schedule.iloc[-1]
    return replace(inputs, patterns=schedule), modes, flows


def prepare_design(case, duration, phase="max_hot", snapshot=None):
    """Apply a simultaneous design load to a copy of the selected workbook data."""
    model = prepare_case(case, duration, phase, snapshot)
    inputs, model.modes, model.design_flows_L_min = design_load(
        model.inputs, list(model.pressure), phase, duration
    )
    model.simulation = replace(model.simulation, inputs=inputs)
    return model


def product_notes(model):
    """Report differences from the school pipe specifications without changing the inputs."""
    notes = []
    for pipe in model.inputs.pipes.itertuples():
        if pipe.element_type != "pipe":
            continue
        key = pipe.Index
        inside = model.network.get_link(key).diameter * 1000
        wall = pipe.e_pipe_m * 1000
        outside = round(inside + 2 * wall, 5)
        expected = cfg.WALL_MM.get(pipe.pipe_material, {}).get(outside)
        if expected is None or not math.isclose(wall, expected, abs_tol=1e-7):
            notes.append(f"{key} differs from the school pipe specifications ({outside:g} mm OD).")
        insulation = pipe.insulation_product
        thickness = pipe.e_insulator_m * 1000
        if not insulation and thickness == 0:
            continue
        if insulation == "ArmaFlex XG":
            minimum = cfg.FOAM_MINIMUM_MM.get(outside)
        elif "ROCKWOOL 800" in insulation:
            minimum = cfg.WOOL_MINIMUM_MM
        else:
            minimum = None
        if minimum is None or pipe.pipe_material != "cu":
            notes.append(f"{key} has no matching school insulation specification.")
        elif thickness + 1e-6 < minimum:
            notes.append(f"{key} has {thickness:g} mm of insulation, below {minimum:g} mm.")
    return notes


def waiting_time(model):
    """Use the volume beyond the last shared loop node and each outlet's design flow."""
    import networkx as nx

    network = model.network
    graph = nx.Graph()
    for name, link in network.pipes():
        volume = 1000 * math.pi * (link.diameter / 2) ** 2 * link.length
        graph.add_edge(link.start_node_name, link.end_node_name, name=name, volume=volume)
    for name, link in network.valves():
        if name.startswith("VH_"):
            graph.add_edge(link.start_node_name, link.end_node_name, name=name, volume=0.0)

    def route(end):
        paths = nx.all_simple_paths(graph, "TMV_CENTRAL", end)
        first = next(paths, None)
        if not first or next(paths, None):
            raise ValueError(f"Expected one supply route to {end}")
        return first

    loop = set(route("P_CIRC_IN"))
    rows = []
    for outlet in sorted(k for k in model.pressure if k[0] in "BS"):
        path = route(outlet)
        start = max(i for i, node in enumerate(path) if node in loop)
        group = next(node for node in path if node.startswith("TMV_LOCAL_"))
        split = path.index(group)

        def litres(nodes):
            return sum(graph[u][v]["volume"] for u, v in zip(nodes, nodes[1:]))

        approach = litres(path[start : split + 1])
        mixed = litres(path[split:])
        seconds = 60 * (approach + mixed) / model.design_flows_L_min[outlet]
        rows.append(
            dict(
                case=model.name,
                fixture=outlet,
                group=group.rsplit("_", 1)[1],
                last_circulating_node=path[start],
                first_link=graph[path[start]][path[start + 1]]["name"],
                approach_L=round(approach, 6),
                downstream_L=round(mixed, 6),
                arrival_s=round(seconds, 6),
                within_30_s=seconds <= 30,
            )
        )
    if not rows:
        raise ValueError("Waiting time requires a washbasin tap or shower.")
    return rows


def temperature_points(model):
    """Use the demand points and local mixer IDs present in this design."""
    if model.phase == "circulation_only":
        return ["H0001", "P_CIRC_IN", "TMV_CENTRAL"]
    points = [name for name in model.pressure if name[0] in "BS"]
    if model.phase == "max_hot":
        points.extend("HIN_" + n for n in model.inputs.valves.index if n.startswith("TMV_LOCAL_"))
    return points


def temperature_summary(mode, traces):
    """Report transient and late temperatures independently of hydraulic limits."""
    rows = []
    for node, values in traces.items():
        if not values or not all(math.isfinite(x) for x in values):
            raise ValueError(f"Missing or invalid temperature reports at {node}")
        row = dict(
            node=node,
            minimum_C=min(values),
            maximum_C=max(values),
            peak_time_s=values.index(max(values)),
            C_at_60_s=values[60] if len(values) > 60 else "",
            C_at_120_s=values[120] if len(values) > 120 else "",
            min_from_1500_s_C=min(values[1500:], default=""),
            max_from_1500_s_C=max(values[1500:], default=""),
            first_at_or_below_20_s="",
            sustained_at_or_below_20_s="",
            first_at_or_above_60_s="",
            samples_over_38_C="",
        )
        if mode == "max_cold" and node.startswith("B"):
            row["first_at_or_below_20_s"] = next((i for i, x in enumerate(values) if x <= 20), "")
            if values[-1] <= 20:
                row["sustained_at_or_below_20_s"] = 1 + max(
                    (i for i, x in enumerate(values) if x > 20), default=-1
                )
        elif mode in ("max_hot", "max_cold"):
            if node.startswith("HIN_"):
                row["first_at_or_above_60_s"] = next(
                    (i for i, x in enumerate(values) if x >= 60), ""
                )
            else:
                row["samples_over_38_C"] = sum(x > 38 + 1e-6 for x in values)
        rows.append(row)
    return rows


class Observe:
    def __init__(self, stop, model, progress=None):
        self.stop = stop
        self.mode = model.phase
        self.duration = model.duration
        self.pressure = model.pressure
        self.velocity = model.velocity
        self.flows = model.design_flows_L_min
        self.outlets = {name for name in self.pressure if name[0] in "BS"}
        self.branches = [
            n for n in model.inputs.valves.index if n == "TMV_CENTRAL" or n.startswith("TMV_LOCAL_")
        ]
        self.tap_settings = {
            name: (model.modes[name], valve.target_T_C)
            for name, valve in model.inputs.valves.iterrows()
            if name.startswith("TMV_B")
        }
        self.progress = progress
        self.pstats = {}
        self.vstats = {}
        self.branch = {}
        self.warnings = set()
        self.t = []
        self.flow_flags = 0
        self.pump_requested_max = 0.0
        self.pump_actual_max = 0.0
        self.pump_mismatch_max = 0.0
        self.startup_temperatures = []
        self.startup_routes = []
        self.tap_checks = 0
        self.hydraulic_samples = 0
        self.issue_counts = Counter()
        self.issue_extrema = {}
        self.refinements = []
        self.delivered = {}
        self.mixer_peaks = {}
        self.central_trace = []
        self.longest_active = {}
        self.shower_trace = []
        self.high_duration = {}
        self.current_means = {}
        self.observed_mixers = {}
        self.flowing_clock = 0.0
        self.expected_time = 0.0
        self.temperatures = {key: [] for key in temperature_points(model)}

    def stop_requested(self, obs):
        return self.stop.exists()

    def __call__(self, obs):
        """Inspect every accepted split, retaining one report per second."""
        t = obs.time_s
        if not math.isclose(t, self.expected_time, rel_tol=0, abs_tol=1e-7):
            raise ValueError(f"Missing hydraulic state at {self.expected_time:g} s.")
        self.expected_time = t + 1 / obs.substeps
        self.hydraulic_samples += 1
        self.step_start = t
        self.observed_mixers = {
            key: (
                mix,
                obs.hydraulics.link_flow_m3_s["VH_" + key] * 60000,
                obs.hydraulics.link_flow_m3_s["VC_" + key] * 60000,
            )
            for key, mix in obs.mixers.items()
            if key in self.branches
        }
        self.issue_counts.update(obs.issues)
        s = obs.hydraulics
        for issue in obs.issues:
            name = issue.split(":")[0]
            if "reverse flow through a check valve" in issue:
                q = -s.link_flow_m3_s[name]
            elif "hydraulic mass balance" in issue:
                net = math.fsum(
                    s.link_flow_m3_s[k]
                    * (1 if obs.network.get_link(k).end_node_name == name else -1)
                    for k in obs.network.get_links_for_node(name)
                )
                q = abs(net - s.node_demand_m3_s[name])
            else:
                continue
            record = self.issue_extrema.setdefault(issue, dict(peak_Lmin=0.0, time_s=None))
            if q * 60000 > record["peak_Lmin"]:
                record.update(peak_Lmin=q * 60000, time_s=t)
        # Check the commands actually sent against this run's chosen design loads.
        for fixture, rate in self.flows.items():
            flow = 0.0 if self.mode == "circulation_only" else rate
            request = 60000 * float(s.fixture_requests_m3_s.get(fixture, 0.0))
            if not math.isclose(request, flow, abs_tol=1e-8):
                raise ValueError(f"{fixture} at {t} s: requested {request} instead of {flow} L/min")
        if self.mode != "circulation_only":
            for name, (mode, target) in self.tap_settings.items():
                valve = obs.mixers[name]
                if (
                    valve.mode != mode
                    or (mode == "automatic" and valve.target_T_C != target)
                    or (mode == "full_cold" and valve.hot_setting_m3_s != 0.0)
                ):
                    raise ValueError(f"{name} at {t} s: incorrect design valve request")
                self.tap_checks += 1
        if obs.substep_index == 0:
            self.t.append(t)
            if obs.substeps > 1:
                self.refinements.append(dict(time_s=t, substeps=obs.substeps))
            for key, trace in self.temperatures.items():
                trace.append(float(obs.network.get_node(key).temperature))
        self.warnings.update(str(w) for w in s.warnings)
        if s.pump_requests_m3_s:
            self.pump_requested_max = max(
                self.pump_requested_max,
                *[abs(float(q)) * 60000 for q in s.pump_requests_m3_s.values()],
            )
            self.pump_actual_max = max(
                self.pump_actual_max,
                *[abs(float(s.link_flow_m3_s[n])) * 60000 for n in s.pump_requests_m3_s],
            )
            self.pump_mismatch_max = max(
                self.pump_mismatch_max,
                *[
                    abs(float(s.link_flow_m3_s[n]) - float(q)) * 60000
                    for n, q in s.pump_requests_m3_s.items()
                ],
            )
        if self.mode == "circulation_only":
            for n, limit in self.velocity.items():
                v = abs(float(s.link_velocity_m_s[n]))
                stat_update(
                    self.vstats.setdefault((n, "full"), new_stat()), v, t, v > float(limit) + 1e-6
                )
        else:
            windows = (
                ("full", "startup_0_60")
                if t <= 60
                else ("full", "settled_1500_1800")
                if t >= 1500
                else ("full",)
            )
            for n, limit in self.pressure.items():
                q = float(s.fixture_requests_m3_s.get(n, 0.0)) * 60000
                if q <= 0:
                    continue
                p = float(s.node_pressure_m[n])
                actual = float(s.node_demand_m3_s.get(n, 0.0)) * 60000
                self.flow_flags += int(abs(actual - q) > 0.01)
                if t <= 120:
                    temp = float(obs.network.get_node(n).temperature)
                    self.startup_temperatures.append(
                        dict(
                            fixture=n,
                            time_s=t,
                            T_C=temp,
                            pressure_m=p,
                            requested_Lmin=q,
                            actual_Lmin=actual,
                        )
                    )
                for key in windows:
                    stat_update(
                        self.pstats.setdefault((n, key), new_stat()), p, t, p + 1e-6 < float(limit)
                    )
            for n, limit in self.velocity.items():
                v = abs(float(s.link_velocity_m_s[n]))
                for key in windows:
                    stat_update(
                        self.vstats.setdefault((n, key), new_stat()), v, t, v > float(limit) + 1e-6
                    )
            for outlet in self.branches:
                for side in ("H", "C"):
                    n = f"V{side}_{outlet}"
                    q = float(s.link_flow_m3_s[n]) * 60000
                    for key in windows:
                        stat_update(self.branch.setdefault((n, key), new_stat()), q, t)
                    if t <= 120:
                        inlet = ("HIN_" if side == "H" else "CIN_") + outlet
                        self.startup_routes.append(
                            dict(
                                time_s=t,
                                valve=n,
                                native_flow_Lmin=q,
                                inlet_pressure_m=float(s.node_pressure_m[inlet]),
                                outlet_pressure_m=float(s.node_pressure_m[outlet]),
                                inlet_T_C=float(obs.network.get_node(inlet).temperature),
                            )
                        )
        if self.progress is not None and obs.substep_index == 0:
            self.progress.emit(obs, t)

    def arrivals(self, histories, duration_s):
        """Measure every arriving water segment at the flowing taps and showers."""
        if not math.isclose(self.step_start, self.flowing_clock, abs_tol=1e-7, rel_tol=0):
            raise ValueError("Discontinuous outlet arrival clock.")
        self.flowing_clock = self.step_start + duration_s
        # Match the temperature at the mixing node to the two inlet streams at
        # that same moment. A shower farther down the pipe has a transport lag.
        for key, (mix, qh, qc) in self.observed_mixers.items():
            a = histories.get(key)
            if not a or qh + qc <= 0:
                continue
            k = max(range(len(a)), key=lambda j: a[j][1])
            pos, peak = a[k]
            if key == "TMV_CENTRAL" and self.mode == "max_cold":
                self.central_trace.append(
                    dict(
                        time_s=self.step_start,
                        interval_s=duration_s,
                        hot_endpoint_C=mix.hot_endpoint_T_C,
                        cold_endpoint_C=mix.cold_endpoint_T_C,
                        hot_ordered_C=mix.hot_inlet_T_C,
                        cold_ordered_C=mix.cold_inlet_T_C,
                        predicted_mean_C=mix.predicted_mixed_T_C,
                        hot_fraction=mix.hot_fraction,
                        requested_hot_Lmin=mix.hot_setting_m3_s * 60000,
                        requested_cold_Lmin=mix.cold_setting_m3_s * 60000,
                        actual_hot_Lmin=qh,
                        actual_cold_Lmin=qc,
                        mixed_min_C=min(v for _, v in a),
                        mixed_max_C=peak,
                        mixed_mean_C=sum(
                            ((a[z + 1][0] if z + 1 < len(a) else duration_s) - x) * v
                            for z, (x, v) in enumerate(a)
                        )
                        / duration_s,
                    )
                )
            if peak <= self.mixer_peaks.get(key, {}).get("peak_C", -math.inf):
                continue

            def at(node):
                return next((v for t, v in reversed(histories.get(node, [])) if t <= pos), None)

            ends = [t for t, v in a[1:]] + [duration_s]
            self.mixer_peaks[key] = dict(
                mixer=key,
                peak_C=peak,
                peak_s=self.step_start + pos,
                peak_segment_s=ends[k] - pos,
                interval_s=duration_s,
                hot_arriving_C=at("HIN_" + key),
                cold_arriving_C=at("CIN_" + key),
                actual_hot_Lmin=qh,
                actual_cold_Lmin=qc,
                requested_hot_Lmin=mix.hot_setting_m3_s * 60000,
                requested_cold_Lmin=mix.cold_setting_m3_s * 60000,
                predicted_mean_C=mix.predicted_mixed_T_C,
                delivered_mean_C=sum((e - start) * v for (start, v), e in zip(a, ends))
                / duration_s,
            )
        for name in self.pressure:
            if name[0] not in "BS":
                continue
            cold = self.mode == "max_cold" and name.startswith("B")
            limit = 20.0 if cold else 38.0
            row = self.delivered.setdefault(
                name,
                dict(
                    fixture=name,
                    comparison_C=limit,
                    duration_s=0.0,
                    minimum_C=math.inf,
                    peak_C=-math.inf,
                    peak_s=None,
                    peak_segment_s=0.0,
                    peak_segment_mL=0.0,
                    above_50_s=0.0,
                    longest_above_50_s=0.0,
                    max_one_second_mean_C=-math.inf,
                    peak_second_mean_C=None,
                    max_mean_second_start_s=None,
                    above_s=0.0,
                    longest_above_s=0.0,
                    excess_Ks=0.0,
                    last_above_end_s=0.0,
                    at_or_below_by_120_s=None,
                ),
            )
            history = histories.get(name)
            if not history or history[0][0] != 0:
                raise ValueError(f"Missing arrival at {name}.")
            integral = self.current_means.get(name, 0.0)
            for i, (start, temp) in enumerate(history):
                end = history[i + 1][0] if i + 1 < len(history) else duration_s
                dt = end - start
                if dt <= 0:
                    continue
                if not math.isfinite(temp):
                    raise ValueError(f"Non-finite arrival at {name}.")
                row["duration_s"] += dt
                row["minimum_C"] = min(row["minimum_C"], temp)
                if temp > row["peak_C"]:
                    row.update(
                        peak_C=temp,
                        peak_s=self.step_start + start,
                        peak_segment_s=dt,
                        peak_segment_mL=self.flows[name] * 1000 * dt / 60,
                    )
                integral += dt * temp
                # A diagnostic band only. Never used as a feasibility criterion.
                if temp > 50:
                    self.high_duration[name] = self.high_duration.get(name, 0.0) + dt
                    row["above_50_s"] += dt
                    row["longest_above_50_s"] = max(
                        row["longest_above_50_s"], self.high_duration[name]
                    )
                else:
                    self.high_duration[name] = 0.0
                if temp > limit + 1e-6:
                    self.longest_active[name] = self.longest_active.get(name, 0.0) + dt
                    row["longest_above_s"] = max(row["longest_above_s"], self.longest_active[name])
                    row["above_s"] += dt
                    row["last_above_end_s"] = self.step_start + end
                else:
                    self.longest_active[name] = 0.0
                if name.startswith("S") and temp > 40:
                    self.shower_trace.append(
                        dict(
                            fixture=name,
                            start_s=self.step_start + start,
                            end_s=self.step_start + end,
                            duration_s=dt,
                            temperature_C=temp,
                            nominal_mL=self.flows[name] * dt * 1000 / 60,
                        )
                    )
                row["excess_Ks"] += dt * max(0.0, temp - limit)

            # The example reports on full seconds even when the controller
            # refines one second into five hydraulic and thermal intervals.
            if abs(self.flowing_clock - round(self.flowing_clock)) < 1e-8:
                sec = round(self.flowing_clock) - 1
                if row["peak_s"] is not None and sec - 1e-8 <= row["peak_s"] < sec + 1:
                    row["peak_second_mean_C"] = integral
                if integral > row["max_one_second_mean_C"]:
                    row.update(max_one_second_mean_C=integral, max_mean_second_start_s=sec)
                integral = 0.0
            self.current_means[name] = integral

    def finish(self, folder):
        save_csv(folder / "central_max_cold.csv", self.central_trace)
        save_csv(
            folder / "shower_segments_over_40.csv",
            self.shower_trace,
            ["fixture", "start_s", "end_s", "duration_s", "temperature_C", "nominal_mL"],
        )
        save_csv(folder / "mixer_peak_intervals.csv", list(self.mixer_peaks.values()))

        def rows(data, limits=None):
            return [
                dict(id=n, window=w, **({"limit": float(limits[n])} if limits else {}), **s)
                for (n, w), s in sorted(data.items())
            ]

        if self.delivered:
            for row in self.delivered.values():
                if not math.isclose(row["duration_s"], self.t[-1], abs_tol=1e-6, rel_tol=0):
                    raise ValueError("Incomplete outlet observations.")
                if row["comparison_C"] == 20 and self.t[-1] > 120:
                    row["at_or_below_by_120_s"] = row["last_above_end_s"] <= 120 + 1e-8
            save_csv(folder / "delivered_temperatures.csv", list(self.delivered.values()))
        save_csv(folder / "refined_intervals.csv", self.refinements, ["time_s", "substeps"])
        if self.t:
            save_csv(
                folder / "temperature_summary.csv",
                temperature_summary(self.mode, self.temperatures),
            )
        save_csv(folder / "fixture_pressure_extrema_m.csv", rows(self.pstats, self.pressure))
        save_csv(folder / "pipe_velocity_extrema_m_s.csv", rows(self.vstats, self.velocity))
        save_csv(folder / "tmv_branch_flow_extrema_Lmin.csv", rows(self.branch))
        save_csv(folder / "startup_fixture_temperatures.csv", self.startup_temperatures)
        save_csv(folder / "startup_tmv_routes.csv", self.startup_routes)
        return dict(
            frames=len(self.t),
            hydraulic_samples=self.hydraulic_samples,
            diagnostic_counts=dict(self.issue_counts),
            diagnostic_flow_extrema=self.issue_extrema,
            all_substeps_checked=(
                self.hydraulic_samples
                == len(self.t) + sum(r["substeps"] - 1 for r in self.refinements)
            ),
            arrivals_complete=(
                self.mode == "circulation_only"
                or (
                    set(self.delivered) == self.outlets
                    and math.isclose(self.flowing_clock, self.duration, abs_tol=1e-7, rel_tol=0)
                )
            ),
            checked_tap_settings=self.tap_checks,
            exact_1s_grid=self.t == list(range(self.duration + 1)),
            native_warnings=sorted(self.warnings),
            velocity_flags={
                w: sum(1 for (n, k), a in self.vstats.items() if k == w and a["violations"])
                for w in ("full", "startup_0_60", "settled_1500_1800")
            },
            pressure_flags={
                w: sum(1 for (n, k), a in self.pstats.items() if k == w and a["violations"])
                for w in ("full", "startup_0_60", "settled_1500_1800")
            },
            fixture_flow_mismatch_samples_over_0p01_Lmin=self.flow_flags,
            maximum_pump_requested_Lmin=self.pump_requested_max,
            maximum_pump_actual_Lmin=self.pump_actual_max,
            maximum_pump_mismatch_Lmin=self.pump_mismatch_max,
        )


def validate(case, duration):
    """Check the feasibility inputs independently of the assessment workbook."""
    model = prepare_design(case, duration, phase="max_hot")
    rows = waiting_time(model)
    notes = product_notes(model)
    for message in notes:
        print(f"{case}: {message}")
    print(
        f"{case}: {sum(not r['within_30_s'] for r in rows)} outlets beyond 30 s, "
        f"longest front arrival {max(r['arrival_s'] for r in rows):.2f} s."
    )
    print(
        f"{case}: {len(model.inputs.pipes):,} elements, {len(model.pressure)} pressure limits, "
        f"{len(notes)} pipe specification notes.",
        flush=True,
    )


def run_phase(batch, case, mode, duration, circulation_snapshot):
    folder = batch / case / mode
    folder.mkdir()
    model = prepare_design(case, duration, phase=mode, snapshot=circulation_snapshot)
    write_link_report(model, folder / "resolved_links.csv")
    observer = Observe(batch / "STOP", model, RunProgress(folder, case, mode, duration))
    if mode == "circulation_only":
        routes = waiting_time(model)
        save_csv(batch / case / "waiting_time.csv", routes)
        print(
            f"{case}: {sum(not r['within_30_s'] for r in routes)} outlets beyond 30 s.", flush=True
        )
    with (folder / "console.log").open("w", encoding="utf-8") as log:

        def note(message):
            print(message, file=log, flush=True)

        started = monotonic()
        cpu_start = process_time()
        options = model.run_options(folder / "run")
        run = model.simulation.run(
            **options,
            stop_when=observer.stop_requested,
            observe_step=observer,
            observe_arrivals=observer.arrivals if mode != "circulation_only" else None,
            note=note,
        )
    elapsed = run.summary["duration_s"]
    complete = elapsed == duration and not run.summary.get("terminated_early")
    row = dict(
        case=case,
        mode=mode,
        duration_s=duration,
        status="COMPLETED" if complete else "STOPPED",
        actual_duration_s=elapsed,
        native_restarts=run.summary.get("hydraulic_restart_count"),
        pressure_reference_solves=run.summary["hydraulic_pressure_reference_count"],
        circulation_reference_reuses=run.summary["hydraulic_circulation_reference_reuses"],
        maximum_reference_exchange_Lmin=run.summary["maximum_pressure_reference_exchange_Lmin"],
        native_recovery_counts=dict(
            Counter(
                str(event.get("native_code")) + " " + str(event.get("outcome"))
                for event in run.summary["hydraulic_recovery_events"]
            )
        ),
        transport_check_valves=run.summary["transport_check_valve_guard"].get("check_valves", {}),
        intervals_checked=run.summary["tmv_demand_intervals_checked"],
        refined_intervals=run.summary["tmv_refined_intervals"],
        extra_intervals=run.summary["tmv_extra_intervals"],
        input_sha256=model.simulation.hashes,
        solver_sha256=options["metadata"]["solver_sha256"],
        pipe_specification_notes=product_notes(model),
        coupling_settings=run.summary["numerical_options"]["coupling"],
        hydraulic_diagnostic_states=run.summary.get("hydraulic_diagnostic_states"),
        hydraulic_diagnostic_examples=run.summary.get("hydraulic_diagnostic_examples", []),
        controller={
            key: run.summary["ordered_volume_diagnostics"][key]
            for key in (
                "split_rule",
                "refinement_triggers",
                "calls",
                "last_package_full_hot",
                "last_package_full_cold",
                "ordered_list_walk",
                "heat_balance",
                "residual_balance",
                "wall_s",
            )
        },
        simulation_wall_s=monotonic() - started,
        simulation_cpu_s=process_time() - cpu_start,
        worker_peak_MiB=worker_peak_mib(),
        separate_pipe_wall=run.summary["numerical_options"]["thermal"]["separate_pipe_wall"],
        heat_substeps=run.summary["heat_substeps"],
        rejected_heat_substeps=run.summary["rejected_heat_substeps"],
        maximum_heat_balance_residual_J=float(run.summary["maximum_heat_balance_residual_J"]),
        maximum_end_wall_water_gap_K=max(
            (
                abs(float(pipe.pipe_wall_temperature - pipe.temperature))
                for _, pipe in run.network.pipes()
                if pipe.thermal_kind == "pipe" and hasattr(pipe, "pipe_wall_temperature")
            ),
            default=0.0,
        ),
        **observer.finish(folder),
    )
    row["hydraulics_clear_for_run"] = (
        complete
        and row["exact_1s_grid"]
        and row["all_substeps_checked"]
        and row["arrivals_complete"]
        and row["hydraulic_samples"] == row["frames"] + row["extra_intervals"]
        and row["intervals_checked"] == (0 if mode == "circulation_only" else duration)
        and not any(
            "requested port flow" in issue
            or "requested pump flow" in issue
            or "negative pressure" in issue
            or "nonfinite" in issue
            for issue in row["diagnostic_counts"]
        )
        and not row["native_warnings"]
        and not row["pressure_flags"]["full"]
        and not row["velocity_flags"]["full"]
        and not row["fixture_flow_mismatch_samples_over_0p01_Lmin"]
        and row["maximum_pump_mismatch_Lmin"] <= 0.01
        # A circulation test needs a pump request. During draws, the
        # residual request depends on the chosen demand and pump settings.
        and (mode != "circulation_only" or row["maximum_pump_requested_Lmin"] > 0)
        and (
            mode == "circulation_only"
            or bool(observer.vstats)
            and bool(observer.pstats)
            and bool(observer.branch)
        )
    )
    if mode == "circulation_only" and complete:
        from thapps.temperature import entry_temperatures

        rows = [
            dict(
                ID=name,
                element_type=pipe.thermal_kind,
                initial_T_C=float(pipe.temperature),
                initial_pipe_wall_T_C=float(
                    getattr(pipe, "pipe_wall_temperature", pipe.temperature)
                ),
                snapshot_time_s=duration,
                **entry_temperatures(pipe),
            )
            for name, pipe in run.network.pipes()
            if pipe.thermal_kind in {"pipe", "heater", "boundary"}
        ]
        save_csv(batch / case / "circulation_bulk.csv", rows)
    write(folder / "check_summary.json", row)
    return row


def run_case(batch, case, duration):
    (batch / case).mkdir()
    circulation = run_phase(batch, case, PHASES[0], duration, None)
    rows = [circulation]
    if circulation["status"] == "COMPLETED":
        for mode in PHASES[1:]:
            if (batch / "STOP").exists():
                break
            rows.append(
                run_phase(batch, case, mode, duration, batch / case / "circulation_bulk.csv")
            )
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=CASES)
    parser.add_argument("--workers", type=int, choices=range(1, 8), default=1)
    parser.add_argument("--validate", action="store_true")
    parser.add_argument(
        "--duration",
        type=int,
        default=DURATION,
        help="seconds per phase, use 1800 for the full checks",
    )
    parser.add_argument("--output-dir", type=Path, default=CHECKS / "results")
    options = parser.parse_args()
    if not 1 <= options.duration <= DURATION:
        parser.error("--duration must be 1–1800 seconds.")
    cases = tuple(dict.fromkeys(options.cases))
    for case in cases:
        validate(case, options.duration)
    if options.validate:
        return 0

    tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    batch = options.output_dir.resolve() / tag
    batch.mkdir(parents=True)
    print(f"Design check results: {batch}", flush=True)
    rows, errors = [], {}
    pool_start = monotonic()
    with ProcessPoolExecutor(max_workers=min(options.workers, len(cases))) as pool:
        futures = {pool.submit(run_case, batch, case, options.duration): case for case in cases}
        for future in as_completed(futures):
            try:
                rows.extend(future.result())
            except Exception as error:
                case = futures[future]
                errors[case] = str(error)
                print(f"{case}: {error}", flush=True)
    complete = len(rows) == len(cases) * len(PHASES) and all(
        row["status"] == "COMPLETED" for row in rows
    )
    clear = complete and all(row["hydraulics_clear_for_run"] for row in rows)
    report = {
        "worker_pool_wall_s": monotonic() - pool_start,
        "completed": complete,
        "duration_s": options.duration,
        "time_step_s": 1,
        "full_design_hydraulic_gate": clear and options.duration == DURATION,
        "checks": rows,
        "errors": errors,
    }
    write(batch / "batch_summary.json", report)
    # Keep a small, portable review package separate from the time-series chunks.

    destination = batch / "School_check_summary.zip"
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as archive:
        archive.write(batch / "batch_summary.json", "batch_summary.json")
        if rows:
            keys = (
                "case",
                "mode",
                "status",
                "separate_pipe_wall",
                "actual_duration_s",
                "simulation_wall_s",
                "simulation_cpu_s",
                "worker_peak_MiB",
                "refined_intervals",
                "heat_substeps",
                "rejected_heat_substeps",
                "maximum_heat_balance_residual_J",
                "maximum_end_wall_water_gap_K",
            )
            save_csv(
                batch / "runtime.csv",
                [
                    {k: row[k] for k in keys}
                    for row in sorted(rows, key=lambda x: (x["case"], PHASES.index(x["mode"])))
                ],
            )
            archive.write(batch / "runtime.csv", "runtime.csv")
            print(f"Worker pool elapsed {report['worker_pool_wall_s'] / 60:.2f} min.")
            for case in sorted(set(row["case"] for row in rows)):
                part = [row for row in rows if row["case"] == case]
                seconds = sum(r["simulation_wall_s"] for r in part)
                peak = max((r["worker_peak_MiB"] or 0.0 for r in part))
                mem = f"{peak:.0f} MiB" if peak else "unavailable"
                print(f"{case}  solver {seconds / 60:.2f} min, worker peak so far {mem}")
        for case in cases:
            for filename in ("waiting_time.csv", "circulation_bulk.csv"):
                path = batch / case / filename
                if path.is_file():
                    archive.write(path, path.relative_to(batch).as_posix())
            for mode in PHASES:
                phase = batch / case / mode
                for name in (
                    "temperature_summary.csv",
                    "delivered_temperatures.csv",
                    "mixer_peak_intervals.csv",
                    "central_max_cold.csv",
                    "shower_segments_over_40.csv",
                    "refined_intervals.csv",
                    "check_summary.json",
                    "fixture_pressure_extrema_m.csv",
                    "pipe_velocity_extrema_m_s.csv",
                    "tmv_branch_flow_extrema_Lmin.csv",
                ):
                    path = phase / name
                    if path.is_file():
                        archive.write(path, path.relative_to(batch).as_posix())
    print(f"Review package: {destination}")
    flagged = [f"{r['case']} {r['mode']}" for r in rows if r["diagnostic_counts"]]
    if flagged:
        print("Review hydraulic diagnostics in check_summary.json for " + ", ".join(flagged) + ".")
    outcome = str(clear) if options.duration == DURATION else "short test only"
    print(
        f"All phases completed: {complete}. Full hydraulic check: {outcome}. "
        "Review waiting times, temperature summaries and delivered temperatures separately."
    )
    return 0 if complete and (clear or options.duration < DURATION) else 1


if __name__ == "__main__":
    raise SystemExit(main())
