"""Read config.py and the three model files, then save one standard THAPPS dashboard."""

from argparse import ArgumentParser
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
import re
import sys

HERE = Path(__file__).resolve().parent
# Prefer the local package when running an example from a source checkout.
if (HERE.parent.parent / "thapps" / "__init__.py").is_file():
    sys.path.insert(0, str(HERE.parent.parent))

if __package__:
    from . import config
else:
    sys.path.insert(0, str(HERE))
    import config

from thapps.coupled import DEFAULT_TIME_STEP_S, CouplingOptions, load_model
from thapps.dashboard import heater_measurements
from thapps.indicators import DEFAULT_CTMI_CARDINAL_C, default_surface_settings
from thapps.inputs import classify_network
from thapps.results import run_log
from thapps.tmv import check_circulation_mode


def project_settings(parser):
    """A project must choose its duration. No school values are inherited."""
    defaults = dict(
        PROJECT=None, CASE="Baseline", LABEL="network", RESULTS_ROOT="results",
        FREE_SPACE_RESERVE_GIB=10.6, INP_FILE="network.inp",
        NETWORK_PROPERTIES_FILE="network_properties.xlsx",
        PHYSICAL_PROPERTIES_FILE="physical_properties.xlsx",
        DURATION_S=None, TIME_STEP_S=DEFAULT_TIME_STEP_S, CLOCK_START=None,
        SOURCE_TEMPERATURE_C=None, PLAN_UNITS_PER_METRE=1,
        CIRCULATION_MODE=None, CTMI_CARDINAL_C=DEFAULT_CTMI_CARDINAL_C,
        HEATER_BOUNDARIES=None,
    )
    for key, value in vars(config).items():
        if key.isupper() and not key.startswith("_"):
            if key not in defaults:
                parser.error(f"config.py — unknown setting {key}. Prefix private constants with _.")
            defaults[key] = value
    return SimpleNamespace(**defaults)


def check_settings(parser, project, settings):
    """Catch common editing errors before creating a result directory."""
    for key, name in (("PROJECT", project), ("CASE", settings.CASE)):
        if (not isinstance(name, str) or not name.strip() or name.endswith((" ", "."))
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or PureWindowsPath(name).is_reserved()):
            parser.error(f"config.py — {key} must be a single valid folder name. For paths use RESULTS_ROOT.")
    if not isinstance(settings.LABEL, str) or not settings.LABEL.strip():
        parser.error("config.py — give LABEL a short description for the dashboard.")
    clock = settings.CLOCK_START
    if clock is not None and not (
        type(clock) is int and 0 <= clock < 86400
        or isinstance(clock, str) and re.search(r"(?:^|\s)(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$", clock.strip())
    ):
        parser.error("config.py — use a start time such as '06:00' or set CLOCK_START = None.")
    for key in ("DURATION_S", "TIME_STEP_S"):
        value = getattr(settings, key)
        if type(value) is not int or value < 1:
            parser.error(f"config.py — use positive whole seconds for {key}.")
    reserve = settings.FREE_SPACE_RESERVE_GIB
    if type(reserve) not in (int, float) or not isfinite(reserve) or reserve < 0:
        parser.error("config.py — FREE_SPACE_RESERVE_GIB must be a finite, non-negative number.")
    scale = settings.PLAN_UNITS_PER_METRE
    if type(scale) not in (int, float) or not isfinite(scale) or scale <= 0:
        parser.error("config.py — PLAN_UNITS_PER_METRE must be finite and positive.")
    try:
        if hasattr(config, "CIRCULATION_MODE"):
            check_circulation_mode(settings.CIRCULATION_MODE)
    except ValueError as exc:
        parser.error(f"config.py — CIRCULATION_MODE. {exc}")
    try:
        indicators = default_surface_settings(settings.CTMI_CARDINAL_C)
    except (TypeError, ValueError) as exc:
        parser.error(f"config.py — check CTMI_CARDINAL_C. {exc}")
    return indicators


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    settings = project_settings(parser)
    parser.add_argument("--validate", action="store_true", help="Check settings and inputs without running")
    parser.add_argument("--duration", type=int, default=settings.DURATION_S,
                        help="Simulate the first N seconds (default: %(default)s)")
    parser.add_argument("--output-dir", type=Path,
                        help="Place dated folders directly here instead of RESULTS_ROOT/project")
    args = parser.parse_args(argv)
    project = HERE.name if settings.PROJECT is None else settings.PROJECT
    indicators = check_settings(parser, project, settings)
    if not 1 <= args.duration <= settings.DURATION_S:
        parser.error(f"Choose a duration between 1 and {settings.DURATION_S} seconds.")
    base = args.output_dir or Path(settings.RESULTS_ROOT) / project
    base = base.expanduser().resolve()

    inputs = HERE / "inputs"
    try:
        model = load_model(
            inputs / settings.INP_FILE,
            inputs / settings.NETWORK_PROPERTIES_FILE,
            inputs / settings.PHYSICAL_PROPERTIES_FILE,
            source_temperature_C=settings.SOURCE_TEMPERATURE_C,
            additional_files={"settings": Path(config.__file__), "runner": Path(__file__)},
        )
    except (OSError, ValueError) as exc:
        parser.error(f"Check the input files and config.py. {exc}")
    pipes = model.inputs.pipes
    ids = pipes.index[pipes.element_type.isin(("pipe", "heater"))]
    try:
        measurements = heater_measurements(ids, settings.HEATER_BOUNDARIES)
    except ValueError as exc:
        parser.error(f"config.py — HEATER_BOUNDARIES. {exc} "
                     "Set HEATER_BOUNDARIES = None if no measurement links are defined.")
    try:
        coupling = CouplingOptions.for_network(
            model.network, model.inputs, circulation_mode=settings.CIRCULATION_MODE
        )
    except ValueError as exc:
        parser.error(f"Check CIRCULATION_MODE and the network workbook. {exc}")
    scheduled = set(model.network.pump_name_list).intersection(model.inputs.patterns.columns)
    if args.validate:
        if model.network.options.hydraulic.headloss != "D-W":
            parser.error("Use HEADLOSS D-W in the INP and supply absolute roughness.")
        if model.network.tank_name_list:
            parser.error("Use pressurised heater links. Free-surface tanks are unsupported.")
        try:
            classify_network(model.network, model.inputs).require_complete()
        except ValueError as exc:
            parser.error(str(exc))
        reports = (args.duration + settings.TIME_STEP_S - 1) // settings.TIME_STEP_S + 1
        links = len(ids)
        print(f"{settings.CASE} inputs and network classification checked.")
        print(f"{links:,} links | {reports:,} saved reports planned | {settings.TIME_STEP_S} s step")
        if scheduled:
            print(f"Circulation · {coupling.circulation_mode} | {', '.join(sorted(scheduled))}")
        source = "Pipes, common source_T" if settings.SOURCE_TEMPERATURE_C is None else "config.py"
        print(f"Reservoir temperature · {model.source_temperature_C:g} °C ({source})")
        print(f"Plan units per metre · {settings.PLAN_UNITS_PER_METRE:g}")
        print("Hot-water system flows and volumes · " + (
            f"{len(settings.HEATER_BOUNDARIES)} measurement rows" if settings.HEATER_BOUNDARIES
            else "no measurement links defined (HEATER_BOUNDARIES)"
        ))
        if measurements:
            print("Check each INP direction against the intended flow (start -> end).")
            for row, links in measurements.items():
                for link_id in links:
                    pipe = model.network.get_link(link_id)
                    print(f"  {row} · {link_id} · {pipe.start_node_name} -> {pipe.end_node_name}")
        print(f"Planned output · {base / '<timestamp>' / settings.CASE}")
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    folder = base / stamp / settings.CASE
    folder.parent.mkdir(parents=True)
    reserve = settings.FREE_SPACE_RESERVE_GIB if args.duration >= 86400 else 0
    log = folder / "supporting_data" / "progress.log"
    with run_log(log, model.inputs, args.duration, reserve_gib=reserve) as (note, progress):
        result = model.run(
            coupling_options=coupling,
            output_dir=folder, on_exists="error", relative_to=HERE,
            label=settings.LABEL, metadata={"case": settings.CASE, "clock_start": settings.CLOCK_START},
            duration_s=args.duration, time_step_s=settings.TIME_STEP_S,
            plan_units_per_metre=settings.PLAN_UNITS_PER_METRE, indicator_options=indicators,
            heater_boundaries=settings.HEATER_BOUNDARIES,
            dashboard=True, note=note, progress=progress,
        )
        if result.dashboard_error or not result.dashboard_opener:
            raise RuntimeError(f"Check the saved results in {folder}. {result.dashboard_error}")


if __name__ == "__main__":
    main()
