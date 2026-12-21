"""Run the school five-day assessment with THAPPS."""

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from zipfile import ZIP_DEFLATED, ZipFile

ASSESSMENT = Path(__file__).resolve().parent
REPOSITORY = ASSESSMENT.parents[2]
if (REPOSITORY / "thapps" / "__init__.py").is_file():
    sys.path.insert(0, str(REPOSITORY))

from examples.school.config import ASSESSMENT_START, CASES, FIVE_DAYS_S, INDICATORS
from examples.school.school_example_utilities.cases import (
    format_parcel_counts,
    parcel_counts,
    prepare_case,
    solver_hashes,
    write_link_report,
)


def run_case(case, batch, duration, parent_batch=None):

    started = perf_counter()
    case_folder = batch / case
    case_folder.mkdir()
    next_progress = 0

    def progress(obs):
        nonlocal next_progress
        time_s = obs.time_s
        if time_s >= next_progress or time_s == duration:
            elapsed = perf_counter() - started
            parcel_text = format_parcel_counts(parcel_counts(obs.network))
            eta = f"{elapsed * (duration - time_s) / time_s / 3600:.2f} h" if time_s else "pending"
            fraction = time_s / duration if duration else 1.0
            print(
                f"{case}: {time_s:,.0f}/{duration:,} s ({fraction:.1%}), "
                f"{parcel_text}, ETA {eta}",
                flush=True,
            )
            next_progress = time_s + 60
        return (
            (batch / "STOP").exists()
            or (case_folder / "STOP").exists()
            or (parent_batch is not None and (parent_batch / "STOP").exists())
        )

    with (case_folder / "console.log").open("w", encoding="utf-8") as log:

        def note(message):
            print(message, file=log, flush=True)

        model = prepare_case(case, duration)
        write_link_report(model, case_folder / "resolved_links.csv")
        run = model.simulation.run(
            **model.run_options(case_folder / "run"), note=note, stop_when=progress
        )
        diagnostics = run.summary["ordered_volume_diagnostics"]
        (case_folder / "list_diagnostics.json").write_text(
            json.dumps(diagnostics, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
    # A requested stop leaves its readable partial stream in place.
    if run.summary.get("terminated_early") or run.summary["duration_s"] != duration:
        return False
    if run.summary["report_frames"] != duration + 1:
        raise ValueError(f"{case} has an incomplete one-second report grid.")
    if INDICATORS.get("enabled", True):
        data = run.summary["indicators"]
        if not (
            data["complete"]
            and data["duration_s"] == duration
            and data["report_frames"] == duration + 1
        ):
            raise ValueError(f"{case} has incomplete indicator records.")
    return True


def review_archive(batch, cases):
    """Collect the per-link summaries and small provenance records without chunks."""
    target = batch / (
        "School_S7X_review.zip" if tuple(cases) == ("S7X",) else "School_assessment_review.zip"
    )
    # Publish only after the whole ZIP is written. Leave the run intact on failure.
    pending = target.with_suffix(".zip.part")
    with ZipFile(pending, "w", ZIP_DEFLATED) as archive:
        archive.write(batch / "batch_status.json", "batch_status.json")
        for case in cases:
            report = batch / case / "resolved_links.csv"
            archive.write(report, report.relative_to(batch).as_posix())
            directory = batch / case / "run"
            if INDICATORS.get("enabled", True):
                for name in ("indicator_summary.json", "indicator_pipe_map.csv"):
                    path = directory / "indicators" / name
                    archive.write(path, path.relative_to(batch).as_posix())
            # Keep run metadata concise. Full diagnostics remain in the run.
            record = json.loads((directory / "run_summary.json").read_text(encoding="utf-8"))
            archive.writestr(f"{case}/run/metadata.json", json.dumps(record["metadata"], indent=2))
    pending.replace(target)
    print(f"Share: {target}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", nargs="+", choices=(*CASES, "S7X"), default=CASES)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=1)
    parser.add_argument(
        "--duration",
        type=int,
        default=FIVE_DAYS_S,
        help="assessment seconds, for short checks or the full five-day run",
    )
    parser.add_argument("--output-dir", type=Path, default=ASSESSMENT / "results")
    parser.add_argument("--validate", action="store_true", help="validate inputs without running")
    args = parser.parse_args()
    if not 0 <= args.duration <= FIVE_DAYS_S:
        parser.error(f"--duration must be between 0 and {FIVE_DAYS_S} s.")
    cases = tuple(dict.fromkeys(args.cases))

    for case in cases:
        model = prepare_case(case, args.duration)
        print(
            f"{case}: {len(model.domains):,} physical links classified, "
            f"{len(model.velocity):,} velocity limits, "
            f"{len(model.thermal.buoyancy_entry_zone_runs)} grouped inclines. "
            + ("S7X temperature snapshot validated." if case == "S7X" else "Workbook initial temperatures validated.")
        )
    if args.validate:
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    batch = args.output_dir.resolve() / stamp
    batch.mkdir(parents=True)
    print(f"Assessment results: {batch}", flush=True)
    version = solver_hashes()
    # Keep the original seven-case completion record and figure inputs
    # independent of the optional scheduling comparison.
    extra = "S7X" in cases and len(cases) > 1
    locations = {case: batch for case in cases}
    if extra:
        locations["S7X"] = batch / "supplementary"
        locations["S7X"].mkdir()
    completed = {}
    with ProcessPoolExecutor(max_workers=min(args.workers, len(cases))) as pool:
        jobs = {
            pool.submit(run_case, case, locations[case], args.duration, batch): case
            for case in cases
        }
        for job in as_completed(jobs):
            case = jobs[job]
            try:
                completed[case] = bool(job.result())
            except Exception as error:
                print(f"{case}: {type(error).__name__}: {error}", flush=True)
                completed[case] = False

    unchanged = version == solver_hashes()
    if not unchanged:
        print(
            "Source files changed during the assessment. Keep the outputs for review.", flush=True
        )
    archives_ok = True
    for folder in dict.fromkeys(locations.values()):
        group = {c: completed[c] for c in cases if locations[c] == folder}
        record = {
            "duration_s": args.duration,
            "time_step_s": 1,
            "clock_start": ASSESSMENT_START,
            "indicators_enabled": INDICATORS.get("enabled", True),
            "solver_sha256": version,
            "all_complete": all(group.values()) and unchanged,
            "completed": group,
        }
        (folder / "batch_status.json").write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8"
        )
        print(f"Status: {folder / 'batch_status.json'}", flush=True)
        if record["all_complete"]:
            try:
                review_archive(folder, group)
            except (OSError, ValueError, KeyError) as error:
                # One archive failure must not hide the other group's completion record.
                archives_ok = False
                print(f"Could not package {folder}. {error}", flush=True)
        else:
            failed = [case for case, finished in group.items() if not finished]
            if failed:
                print("Incomplete cases: " + ", ".join(failed), flush=True)
    return 0 if all(completed.values()) and unchanged and archives_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
