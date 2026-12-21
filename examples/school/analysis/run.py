"""Estimate the S0 to S1 energy contributions using four matched two-day runs."""

import argparse
import csv
import json
import math
from importlib.metadata import version
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from zipfile import ZIP_DEFLATED, ZipFile

if __name__ == "__main__" and not {"-h", "--help"}.intersection(sys.argv[1:]):
    print("Loading THAPPS and checking the S0 and S1 inputs...", flush=True)

import networkx as nx
import numpy as np

ANALYSIS = Path(__file__).resolve().parent
ROOT = ANALYSIS.parents[2]
sys.path.insert(0, str(ROOT))

from examples.school import config as cfg
from examples.school.school_example_utilities.cases import (
    format_parcel_counts,
    parcel_counts,
    prepare_case,
    write_link_report,
)
from thapps.coupled import run_coupled
from thapps.results import ChunkedResultStore

OUTPUT = ANALYSIS / "results"
BASIS = "THAPPS v1.0.0 school example with consistent mixer losses and revised supply diameters"
DAY = 86_400
DURATION = 2 * DAY
PUMP = "P_CIRC"
TAKE_OFF = {"S0": "H0009", "S1": "H_S1_RET"}
ENERGY = {"external_energy_input": "E_ext_J", "gross_radial_heat_exchange": "Q_r_gross_J"}

# Each row identifies the source of the layout, circulation request and
# return insulation, respectively. The insertion order defines the comparison.
CASES = {
    "S0": ("S0", "S0", "S0"),
    "A_lower_flow": ("S0", "S1", "S0"),
    "B_relocated": ("S1", "S1", "S0"),
    "S1": ("S1", "S1", "S1"),
}
STEPS = ("circulation_flow", "relocation_and_pipe_design", "return_insulation")


def write_json(path, record):
    payload = json.dumps(record, indent=2, allow_nan=False, default=str)
    path.write_text(payload + "\n", encoding="utf-8")


def return_pipes(model):
    """Follow the return to the pump, then both paths from its outlet."""
    graph = nx.Graph()
    for name, pipe in model.network.pipes():
        if model.inputs.pipes.at[name, "element_type"] == "pipe":
            graph.add_edge(pipe.start_node_name, pipe.end_node_name, ID=name)
    pump = model.network.get_link(PUMP)
    paths = [
        (TAKE_OFF[model.name], pump.start_node_name),
        (pump.end_node_name, "C_CENTRAL_JOIN"),
        (pump.end_node_name, f"HP_{model.name}_N011"),
    ]
    selected = set()
    for start, end in paths:
        nodes = nx.shortest_path(graph, start, end)
        selected.update(graph[a][b]["ID"] for a, b in zip(nodes, nodes[1:]))
    return sorted(selected)


def two_days(patterns, flow):
    """Retain the first school day and follow it with a continuous day without draws."""
    period = patterns.loc[patterns.index < DAY].copy()
    period.loc[DAY] = 0.0
    period.loc[DURATION] = 0.0
    period[PUMP] = flow
    return period


def study_settings():
    """Read the two endpoint designs. All quantities are in SI units."""
    settings = {}
    for parent in ("S0", "S1"):
        model = prepare_case(parent, DURATION)
        pipes = return_pipes(model)
        rates = model.inputs.patterns[PUMP].unique()
        insulation = model.inputs.pipes.loc[pipes, "e_insulator_m"].unique()
        if len(rates) != 1 or len(insulation) != 1:
            raise ValueError(f"{parent}: this comparison assumes a constant circulation request "
                             "and one insulation thickness along the return.")
        flow = float(rates[0])
        schedule = two_days(model.inputs.patterns, flow).drop(columns=PUMP).sort_index(axis=1)
        if parent == "S0":
            baseline = schedule
        elif not schedule.equals(baseline):
            raise ValueError("The two assessment workbooks have different school-day draws.")
        litres = np.dot(np.diff(schedule.index), schedule.sum(axis=1).iloc[:-1]) * 1000
        settings[parent] = dict(flow_m3_s=flow, insulation_m=float(insulation[0]), pipes=pipes,
                                school_day_L=float(litres))
    return settings


def diagnostic_inputs(model, settings, name):
    """Apply the two experimental controls to independent in-memory tables."""
    parent, circulation, insulation = CASES[name]
    pipes = model.inputs.pipes.copy()
    pipes.loc[settings[parent]["pipes"], "e_insulator_m"] = settings[insulation]["insulation_m"]
    patterns = two_days(model.inputs.patterns, settings[circulation]["flow_m3_s"])
    return replace(model.inputs, patterns=patterns, pipes=pipes)


class IndicatorReports(ChunkedResultStore):
    """Keep THAPPS indicator files and solver diagnostics without saving network chunks."""

    chunk_frames = cfg.CHUNK_FRAMES

    def __init__(self, folder):
        # Reuse native save_events() for compact hydraulic evidence. The
        # indicator tracker writes the series independently of network chunks.
        self.folder = folder
        self.event_files = 0
        self.frames = 0

    def append(self, batch):
        self.frames += len(batch.diagnostics)

    def finish(self, summary, network, **kwargs):
        return dict(summary, saved_report_count=self.frames)


def simulate(model, inputs, folder, progress, note):
    """Use the same thermal, hydraulic and indicator settings as the school assessment."""
    return run_coupled(
        model.network, inputs, model.simulation.interpolators,
        duration_s=model.duration, time_step_s=1,
        source_temperature_C=model.simulation.source_temperature_C,
        factor=cfg.AXIAL_CONVECTION_FACTOR, tmv_modes=model.modes,
        minimum_fixture_pressure_m=model.pressure, thermal_options=model.thermal,
        coupling_options=cfg.coupling_options(model.name, True, inputs.patterns),
        indicator_options=cfg.indicator_options(model.domains, model.reset_outlets, folder),
        result_sink=IndicatorReports(folder), stop_when=progress, note=note,
    )


def run_case(name, settings, batch, duration):
    folder = batch / name
    folder.mkdir()
    if (batch / "STOP").exists():
        return False
    model = prepare_case(CASES[name][0], duration)
    write_link_report(model, folder / "resolved_links.csv")
    inputs = diagnostic_inputs(model, settings, name)
    started = perf_counter()
    next_report = 0

    def progress(obs):
        nonlocal next_report
        t = obs.time_s
        if t >= next_report or t == duration:
            eta = (perf_counter() - started) * (duration - t) / t / 3600 if t else None
            parcel_text = format_parcel_counts(parcel_counts(obs.network))
            remaining = f"{eta:.2f} h" if t else "pending"
            print(f"{name}: {t:,.0f}/{duration:,} s ({t / duration:.1%}), "
                  f"{parcel_text}, ETA {remaining}", flush=True)
            next_report = t + 60
        return (batch / "STOP").exists() or (folder / "STOP").exists()

    with (folder / "console.log").open("w", encoding="utf-8") as log:
        def note(message):
            print(message, file=log, flush=True)

        summary = simulate(model, inputs, folder, progress, note)
    write_json(folder / "solver_summary.json", summary)
    data = summary["indicators"]
    return (
        data["complete"]
        and math.isclose(data["duration_s"], duration, abs_tol=1e-5)
        and summary["saved_report_count"] == data["report_frames"] == duration + 1
    )


def two_day_energy(folder):
    """Split cumulative energies at the exact 24 h boundary and convert J to kWh."""
    summary = json.loads((folder / "indicator_summary.json").read_text(encoding="utf-8"))
    if not (summary["complete"] and summary["report_frames"] == DURATION + 1
            and math.isclose(summary["duration_s"], DURATION, abs_tol=1e-5)):
        raise ValueError(f"Incomplete contribution run in {folder}")
    checkpoints = {}
    with (folder / "indicator_timeseries.csv").open(encoding="utf-8-sig", newline="") as stream:
        for expected, row in enumerate(csv.DictReader(stream)):
            if float(row["time_s"]) != expected or expected > DURATION:
                raise ValueError(f"Unexpected report time in {folder} at {expected} s")
            if expected in (0, DAY, DURATION):
                checkpoints[expected] = {k: float(row[k]) for k in ENERGY.values()}
    if len(checkpoints) != 3:
        raise ValueError(f"Missing energy checkpoint in {folder}")
    values = {}
    for metric, key in ENERGY.items():
        start, middle, end = (checkpoints[t][key] for t in (0, DAY, DURATION))
        if not (all(map(math.isfinite, (start, middle, end)))
                and math.isclose(end - start, summary[key], rel_tol=1e-9, abs_tol=1e-5)):
            raise ValueError(f"{folder}: cumulative values and summary disagree for {key}.")
        school, idle = (middle - start) / 3.6e6, (end - middle) / 3.6e6
        values[metric] = (school, idle, 3 * school + 2 * idle)
    return values


def contributions(energies):
    """Allocate the estimated reduction in the order of the three design changes."""
    cases = list(CASES)
    for metric in ENERGY:
        total = energies["S0"][metric][2] - energies["S1"][metric][2]
        for step, before, after in zip(STEPS, cases[:-1], cases[1:], strict=True):
            saving = [a - b for a, b in zip(energies[before][metric], energies[after][metric])]
            share = 100 * saving[2] / total if abs(total) > 1e-12 else None
            yield (metric, step, before, after, *saving, total, share)


def summarise(batch):
    energies = {name: two_day_energy(batch / name / "indicators") for name in CASES}
    with (batch / "case_energy.csv").open("w", newline="", encoding="utf-8") as out:
        table = csv.writer(out)
        table.writerow(["case", "indicator", "school_day_kWh", "no_draw_day_kWh",
                        "estimated_five_day_kWh"])
        for name, metrics in energies.items():
            for metric, values in metrics.items():
                table.writerow([name, metric, *values])
    with (batch / "contributions.csv").open("w", newline="", encoding="utf-8") as out:
        table = csv.writer(out)
        table.writerow(["indicator", "step", "from", "to", "school_day_saving_kWh",
                        "no_draw_day_saving_kWh", "estimated_five_day_saving_kWh",
                        "estimated_total_saving_kWh", "share_percent"])
        table.writerows(contributions(energies))


def sources():
    files = [Path(__file__).resolve(), Path(cfg.__file__), *sorted((ROOT / "thapps").glob("*.py")),
             cfg.SCHOOL / "school_example_utilities/cases.py",
             cfg.SCHOOL / "inputs/physical_properties.xlsx"]
    for label in ("s0", "s1"):
        base = cfg.SCHOOL / "inputs" / label
        files.extend([base / "network.inp", base / "network_properties_assessment.xlsx"])
    return {p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()).hexdigest() for p in files}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validate", action="store_true", help="check inputs without running")
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--duration", type=int, default=DURATION, help="seconds per case")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if not 1 <= args.duration <= DURATION:
        parser.error(f"Choose 1 to {DURATION} seconds.")
    if not cfg.INDICATORS.get("enabled", True):
        parser.error("The contribution calculation requires energy indicators. Enable INDICATORS in config.py.")
    hashes = sources()
    settings = study_settings()
    for name, (layout, flow, insulation) in CASES.items():
        print(f"{name}: {layout} layout, {settings[flow]['flow_m3_s'] * 60000:.3f} L/min, "
              f"{settings[insulation]['insulation_m'] * 1000:g} mm on "
              f"{len(settings[layout]['pipes'])} return pipes, "
              f"{settings[layout]['school_day_L']:g} L on the school day.")
    if args.validate:
        print("Inputs checked. No simulations started.")
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    batch = args.output_dir.resolve() / stamp
    batch.mkdir(parents=True)
    print(f"Results: {batch}", flush=True)
    protocol = dict(
        basis=BASIS, duration_s=args.duration, time_step_s=1, day_s=DAY, weights=[3, 2],
        cases=CASES, sources_per_case=["layout", "circulation", "return_insulation"],
        settings=settings, sha256=hashes, python=sys.version,
        packages={name: version(name) for name in ("wntr", "numpy", "scipy", "pandas", "networkx")},
    )
    write_json(batch / "protocol.json", protocol)
    completed = {}
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        jobs = {name: pool.submit(run_case, name, settings, batch, args.duration) for name in CASES}
        for name, job in jobs.items():
            try:
                completed[name] = job.result()
            except Exception as error:
                completed[name] = False
                print(f"{name}: {type(error).__name__}: {error}", flush=True)
    files_unchanged = hashes == sources()
    success = all(completed.values()) and files_unchanged
    full = success and args.duration == DURATION
    status = dict(
        basis=BASIS, duration_s=args.duration, completed=completed, files_unchanged=files_unchanged,
        all_complete=success, contributions_available=False,
    )
    write_json(batch / "batch_status.json", status)
    if full:
        summarise(batch)
        status["contributions_available"] = True
        write_json(batch / "batch_status.json", status)
        archive = batch / "School_contributions_review.zip"
        with ZipFile(archive, "w", ZIP_DEFLATED) as review:
            for path in sorted(batch.glob("*.csv")) + sorted(batch.glob("*.json")):
                review.write(path, path.name)
            for name in CASES:
                path = batch / name / "indicators" / "indicator_summary.json"
                review.write(path, path.relative_to(batch).as_posix())
        print(f"Share: {archive}")
    elif success:
        print("Short check complete. Percentages require four complete 48 h runs.")
    else:
        print("One or more runs failed or the files changed. No contribution estimates written.")
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
