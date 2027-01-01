"""Coordinate live valve control, hydraulic events, thermal transport and reporting."""

from __future__ import annotations

import logging
import re
import threading
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import perf_counter

import numpy as np
import pandas as pd
import wntr
from wntr.sim.results import SimulationResults

from .hydraulics import HydraulicConvergenceError, HydraulicStepper
from .inputs import (
    NetworkInputs,
    apply_initial_temperatures,
    build_interpolators,
    load_network_properties,
    load_physical_property_tables,
    sample_patterns,
    validate_network_ids,
)
from .results import (
    KPA_PER_METRE,
    ChunkedResultStore,
    _dashboard_pipe_properties,
    emit,
    export_coupled_run,
    save_hydraulic_failure,
)
from .temperature import (
    AXIAL_CONVECTION_FACTOR,
    SimulationContext,
    ThermalOptions,
    TransportOptions,
    _routing,
    advance_thermal_interval,
    clean_flows,
    init_heat_tracking,
    initialise_temperature,
    prepare_packages,
    refresh_flowing_nodes,
    suppressed_convection_diagnostics,
    update_heat,
)
from .tmv import (
    FeasibilityIssues,
    OrderedVolumeControl,
    TMVController,
    UpstreamVolumeControl,
    check_circulation_mode,
    check_circulation_pumps,
    measure_stream_step,
    mixed_temperature,
    solve_hybrid_step,
    solve_stream_step,
)

# ==========================================================================
# File-based model preparation and execution
# ==========================================================================


DEFAULT_TIME_STEP_S = 5


@dataclass(frozen=True)
class CoupledModel:
    """Prepared network, thermal data and a record of the files that were read."""

    network: object
    inputs: NetworkInputs
    interpolators: dict
    source_temperature_C: float
    paths: dict[str, Path]
    hashes: dict[str, str]

    def run(
        self,
        *,
        output_dir=None,
        results_dir=None,
        dashboard=True,
        dashboard_block_reports=360,
        heater_boundaries=None,
        on_exists="number",
        duration_s=1800,
        time_step_s=DEFAULT_TIME_STEP_S,
        factor=AXIAL_CONVECTION_FACTOR,
        plan_units_per_metre=None,
        circulation_mode=None,
        ctmi_cardinal_C=None,
        minimum_fixture_pressure_m=None,
        velocity_limits_m_s=None,
        chunk_frames=120,
        label="network",
        metadata=None,
        relative_to=None,
        note=print,
        **options,
    ):
        """Run once in memory or stream into a new output directory.

        For the flow table, set heater_boundaries to a dictionary such as
        {"fresh": "ColdFeed", "outlet": "HotOutlet"}. Use a list of link
        IDs for parallel feeds. Each link follows the INP direction.
        Set plan_units_per_metre for plans drawn in units other than metres.
        Explicit thermal_options already contain their own drawing scale.
        By default, compensate draws on the mixer supplying a scheduled
        pump. Standalone schedules apply directly. Set circulation_mode
        for a different operating rule or ctmi_cardinal_C for a different
        original CTMI. Each replaces only that choice. Do not also pass
        the corresponding coupling_options or indicator_options argument.
        Pass advanced controls and observers as for run_coupled.
        Load a fresh model for an independent initial state. File records use
        basenames unless relative_to identifies a common directory.
        results_dir groups runs by INP stem. output_dir names a run directly.
        A repeated name gets a numeric suffix unless on_exists="error".
        Saved projects always record inner wall temperature and both surface histories.
        Their defaults use an implicit separate wall and default_surface_settings().
        A dashboard project keeps raw files in supporting_data and its
        movable viewer in dashboard. run.storage_path identifies the data.
        With dashboard=False, the requested folder holds the raw files directly.
        An explicit lumped-wall calculation remains
        available through run_coupled and the in-memory interface.
        """
        if output_dir is not None and results_dir is not None:
            raise ValueError("Select output_dir or results_dir, not both.")
        folder = Path(output_dir) if output_dir is not None else None
        if results_dir is not None:
            folder = Path(results_dir) / self.paths["inp"].stem
        if on_exists not in ("number", "error"):
            raise ValueError("Choose number or error for on_exists.")
        if folder is not None and dashboard and (
            type(dashboard_block_reports) is not int or not 2 <= dashboard_block_reports <= 3600
        ):
            raise ValueError("Select between 2 and 3600 reports per block.")
        if folder is not None and folder.name in ("", ".", ".."):
            raise ValueError("Choose a named run folder or use results_dir for a project.")
        if heater_boundaries is not None:
            from .dashboard import heater_measurements
            pipes = self.inputs.pipes
            ids = pipes.index[pipes.element_type.isin(("pipe", "heater"))]
            heater_boundaries = heater_measurements(ids, heater_boundaries)
        if options.get("coupling_options") is None:
            options["coupling_options"] = CouplingOptions.for_network(
                self.network, self.inputs, circulation_mode=circulation_mode
            )
        elif circulation_mode is not None:
            raise ValueError("Specify circulation_mode once, directly or in coupling_options.")
        if ctmi_cardinal_C is not None:
            if options.get("indicator_options") is not None:
                raise ValueError("Specify CTMI once, in ctmi_cardinal_C or indicator_options.")
            from .indicators import default_surface_settings
            options["indicator_options"] = default_surface_settings(ctmi_cardinal_C)
        if options.get("thermal_options") is None:
            options["thermal_options"] = ThermalOptions.for_network(
                self.network, self.inputs, 1.0 if plan_units_per_metre is None else plan_units_per_metre
            )
        elif plan_units_per_metre is not None:
            raise ValueError("Specify the plan scale once, in plan_units_per_metre or thermal_options.")
        if folder is not None:
            if options.get("record_wall_history") is not None and options["record_wall_history"] is not True:
                raise ValueError("Wall history is automatic and cannot be disabled.")
            if not options["thermal_options"].separate_pipe_wall:
                raise ValueError("Saved projects require separate_pipe_wall=True. "
                                 "Use run_coupled for a lumped-wall research calculation.")
            if options.get("indicator_options") is None:
                from .indicators import default_surface_settings
                options["indicator_options"] = default_surface_settings()
            settings = dict(options["indicator_options"])
            if not settings.get("enabled", True):
                raise ValueError("Saved projects require surface indicators.")
            if settings.setdefault("fixed_location_temperature", "inner_surface") != "inner_surface":
                raise ValueError("Saved projects require fixed_location_temperature='inner_surface'.")
            options["indicator_options"] = settings
        indicators = options.get("indicator_options")
        save_indicators = folder is not None and indicators and indicators.get("enabled", True)
        if save_indicators and indicators.get("output_dir"):
            destination = Path(indicators["output_dir"]).resolve()
            allowed = {folder.resolve() / "indicators"}
            if dashboard:
                allowed.add(folder.resolve() / "supporting_data" / "indicators")
            if destination not in allowed:
                raise ValueError(
                    "Omit indicator_options['output_dir'] to keep indicators inside the saved run."
                )
        if "result_sink" in options:
            raise TypeError("Use output_dir for streaming or run_coupled for a custom sink.")
        if folder is None and (metadata is not None or velocity_limits_m_s is not None):
            raise ValueError("File metadata and velocity summaries require a saved run directory.")

        self._check_files()
        sink = None
        started = perf_counter()
        if folder is not None:
            root = Path(relative_to).resolve() if relative_to is not None else None
            records = {}
            for key, path in self.paths.items():
                name = path.name
                if root is not None and path.is_relative_to(root):
                    name = path.relative_to(root).as_posix()
                records[key] = dict(path=name, sha256=self.hashes[key])
            from . import __version__

            data = dict(metadata or {})
            data["thapps_version"] = __version__
            # Use the thermal calculation's plan scale when exporting a map.
            thermal = options.get("thermal_options")
            if thermal is not None:
                data["map_units_per_metre"] = thermal.orientation_map_units_per_metre
            data.update(
                duration_s=duration_s,
                time_step_s=time_step_s,
                started_utc=datetime.now(timezone.utc).isoformat(),
                source_temperature_C=self.source_temperature_C,
                axial_convection_factor=factor,
                input_files=records,
                initial_temperature_basis=(
                    "bulk_snapshot" if "initial_temperature_file" in self.paths else "workbook"
                ),
                wntr_version=wntr.__version__,
                pressure_reporting_kPa_per_m=KPA_PER_METRE,
                pressure_requirements_m=minimum_fixture_pressure_m or {},
                velocity_limits_m_s=velocity_limits_m_s or {},
                tmv_mode_overrides=options.get("tmv_modes"),
            )
            # ChunkedResultStore reserves its run directory with an exclusive mkdir.
            # Only the collision on that directory can cause a retry.
            requested = folder
            suffix = 1
            while True:
                try:
                    if folder.is_symlink() or getattr(folder, "is_junction", lambda: False)():
                        raise FileExistsError("Choose a regular project directory.")
                    sink = ChunkedResultStore(
                        folder, self.inputs, pressure_requirements_m=minimum_fixture_pressure_m,
                        velocity_limits_m_s=velocity_limits_m_s, chunk_frames=chunk_frames, note=note,
                        project=bool(dashboard),
                    )
                    break
                except FileExistsError as exc:
                    if (on_exists == "error" or not exc.filename
                            or Path(exc.filename) != folder.resolve()):
                        raise
                    suffix += 1
                    folder = requested.with_name(f"{requested.name}_{suffix}")
            project = folder.resolve()
            folder = sink.folder
            emit(note, f"Results · {project}")
            if save_indicators:
                options["indicator_options"] = dict(indicators, output_dir=str(folder / "indicators"))
            if dashboard:
                data["dashboard_name"] = project.name if project.name != "run" else str(
                    data.get("case") or self.paths["inp"].stem
                )
                if (not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]+', data["dashboard_name"])
                        or data["dashboard_name"] in (".", "..")):
                    data["dashboard_name"] = project.name
            sink.metadata = data.copy()

        try:
            run = run_coupled(
                self.network, self.inputs, self.interpolators,
                duration_s=duration_s, time_step_s=time_step_s,
                source_temperature_C=self.source_temperature_C, factor=factor,
                minimum_fixture_pressure_m=minimum_fixture_pressure_m,
                note=note, result_sink=sink, **options,
            )
        except HydraulicConvergenceError as exc:
            if folder is not None:
                save_hydraulic_failure(exc, folder)
            raise

        if folder is not None:
            self._check_files()
            data["simulation_wall_s"] = perf_counter() - started
            if dashboard:
                # Keep construction data with the run so a later export never has to
                # choose between similarly named input workbooks.
                data["dashboard_pipe_properties"] = _dashboard_pipe_properties(self.inputs)
                if not save_indicators:
                    from .inputs import classify_network
                    # Keep unresolved classifications blank. Indicator reports, when
                    # available, carry their own explicit domain assignments.
                    data["dashboard_domains"] = classify_network(self.network, self.inputs).domains
                # Preserve physical membership for generic runs without indicator tables.
                data["dashboard_elements"] = {
                    name: link.thermal_kind for name, link in run.network.pipes()
                    if link.thermal_kind in ("pipe", "heater")
                }
            export_coupled_run(
                run, self.inputs, folder, label=label, metadata=data,
                pressure_requirements_m=minimum_fixture_pressure_m,
                velocity_limits_m_s=velocity_limits_m_s, note=note,
                export_format="csv", csv_compression="gzip",
            )
            radial_rows = None
            if not run.summary.get("terminated_early") and run.summary.get("wall_history") != [
                "inner", "nowTWPE", "nowLR"
            ]:
                raise RuntimeError("The saved run lacks required pipe histories.")
            if not run.summary.get("terminated_early") and duration_s > 0:
                from .heat_loss import save_radial
                lengths = {key: float(pipe.length) for key, pipe in run.network.pipes()
                           if pipe.thermal_kind == "pipe"}
                if lengths:
                    radial_rows = save_radial(folder, label, lengths, duration_s, note=note)
            if dashboard and not run.summary.get("terminated_early") and duration_s > 0:
                try:
                    from .dashboard import Case, export_dashboard, project_opener
                    name = data["dashboard_name"]
                    display = str(label) if label != "network" else self.paths["inp"].stem
                    title = name if name == display else f"{name} · {display}"
                    run.dashboard_path = export_dashboard(
                        Case(title, folder, self.paths["inp"]),
                        project / "dashboard" / (name + ".html"),
                        block_reports=dashboard_block_reports, note=note,
                        heater_boundaries=heater_boundaries, _radial_rows=radial_rows,
                    )
                    run.dashboard_opener = project_opener(run.dashboard_path)
                    opener = run.dashboard_opener
                    action = f'python "{opener}"' if opener.suffix == ".pyz" else str(opener)
                    emit(note, f"Open dashboard · {action}")
                except Exception as exc:
                    # The completed run is already on disk. A viewer problem should
                    # never mark the simulation as failed or cause it to run again.
                    import warnings
                    run.dashboard_error = f"{type(exc).__name__}: {exc}"
                    message = (f"Results saved in {folder}. Dashboard export failed. "
                               f"Re-export from the saved results. {run.dashboard_error}")
                    emit(note, message)
                    warnings.warn(message, RuntimeWarning, stacklevel=2)
        return run

    def _check_files(self):
        """Prevent the results from being associated with an edited input set."""
        for key, path in self.paths.items():
            if sha256(path.read_bytes()).hexdigest() != self.hashes[key]:
                raise RuntimeError(f"File changed after preparation: {path.name}. Reload the model.")


def load_model(
    inp,
    network_properties,
    physical_properties,
    *,
    initial_temperatures=None,
    source_temperature_C=None,
    additional_files=None,
) -> CoupledModel:
    """Read a network and two workbooks and prepare the coupled calculation.

    initial_temperatures may point to an exported bulk-temperature snapshot.
    The reservoir temperature defaults to a common workbook boundary value.
    additional_files records optional files used by a caller for reproducibility.
    """
    paths = {
        "inp": Path(inp).resolve(),
        "network_properties": Path(network_properties).resolve(),
        "physical_properties": Path(physical_properties).resolve(),
    }
    if initial_temperatures is not None:
        paths["initial_temperature_file"] = Path(initial_temperatures).resolve()
    for key, filename in (additional_files or {}).items():
        if key in paths or key == "initial_temperature_file":
            raise ValueError(f"Reserved input file key: {key}")
        paths[key] = Path(filename).resolve()
    hashes = {key: sha256(path.read_bytes()).hexdigest() for key, path in paths.items()}

    network = wntr.network.WaterNetworkModel(str(paths["inp"]))
    inputs = load_network_properties(paths["network_properties"])
    validate_network_ids(inputs, network)
    inputs = apply_initial_temperatures(inputs, paths.get("initial_temperature_file"))
    if source_temperature_C is None:
        sources = inputs.pipes.loc[inputs.pipes.element_type == "boundary", "source_T_C"]
        if sources.empty or not np.allclose(sources, sources.iloc[0], rtol=0, atol=1e-8):
            reason = ("no boundary rows" if sources.empty else "different boundary temperatures")
            raise ValueError(
                f"With {reason} in Pipes, give the reservoir temperature in °C "
                "using SOURCE_TEMPERATURE_C in config.py or source_temperature_C in load_model(). "
                "Keep source_T on each boundary row."
            )
        source_temperature_C = sources.iloc[0]
    if not np.isfinite(float(source_temperature_C)):
        raise ValueError("The source temperature must be finite.")

    tables = load_physical_property_tables(paths["physical_properties"])
    materials = set(inputs.pipes.loc[inputs.pipes.element_type == "pipe", "pipe_material"])
    required = {"w_rho", "w_cp", "w_k", "w_mu", "w_beta", "a_rho", "a_cp", "a_k", "a_mu"}
    required.update(f"{m}_{prop}" for m in materials for prop in ("rho", "cp", "k"))
    if required - set(tables):
        raise ValueError(f"Missing physical properties {sorted(required - set(tables))}")
    return CoupledModel(
        network, inputs, build_interpolators(tables), float(source_temperature_C), paths, hashes
    )


# ==========================================================================
# Simulation options, observations and integration loop
# ==========================================================================


@dataclass(frozen=True)
class CouplingOptions:
    # Reporting thresholds only. Native EPANET options determine hydraulic
    # convergence; these values never reject or retry a returned solution.
    flow_absolute_tolerance_m3_s: float = 2e-8
    flow_relative_tolerance: float = 1e-3
    pressure_tolerance_m: float = 1e-5
    stop_on_infeasible: bool = False  # Deprecated, accepted but ignored.
    max_internal_steps: int = 1000000
    hydraulic_interval_s: int | None = None
    hydraulic_accuracy: float = 1e-8
    hydraulic_length_scale: float = 10.0
    diagnose_suppressed_convection: bool = True
    zero_fcv_mode: str = "active"
    tmv_fcv_control: str = "dual"
    circulation_mode: str = "additive"
    hydraulic_failure_recovery: str = "none"
    hydraulic_max_restarts: int = 3
    # The legacy field above remains readable in old saved configurations.
    # This physical-time allowance is authoritative for coupled runs.
    hydraulic_max_restarts_per_step: int = 3
    tmv_temperature_mode: str = "ordered_volume"
    stationary_zero_flow: bool = False
    tmv_stream_max_iterations: int = 40
    tmv_stream_fraction_tolerance: float = 2e-6
    tmv_stream_temperature_tolerance_C: float = 0.002
    tmv_stream_relaxation: float = 0.7
    record_tmv_streams: bool = False
    hydraulic_isolated_reference: str = "none"
    hydraulic_recovery_order: str = "restart_first"
    # None enables reuse automatically for the existing compatible recovery policy.
    hydraulic_reuse_circulation_reference: bool | None = None
    tmv_hybrid_temperature_span_C: float = 0.1

    # Values above one enable demand-gated refinement for ordered-volume TMVs.
    tmv_demand_substeps: int = 1
    tmv_refinement_span_C: float = 2.0

    @classmethod
    def for_network(cls, wn, inputs, *, circulation_mode=None):
        """Standard coupled solve. Preserve time-dependent EPANET inputs.

        A project can select its circulation rule independently of the solver.
        Direct calls without a mode compensate mixer-fed circulation and
        follow the schedule directly for a standalone pump.

        A listed pump has a workbook command. An unlisted pump with a speed
        pattern, a reservoir head pattern or a native control needs the
        original EPANET clock. Subdivision and restarts assume fixed inputs.
        """
        scheduled = set(inputs.patterns.columns) & set(wn.pump_name_list)
        if circulation_mode is None:
            owned = any(scheduled.intersection(inputs.valves.loc[name, "supplies"])
                        for name in inputs.tmv_order)
            circulation_mode = "demand_compensated" if owned or not scheduled else "additive"
        check_circulation_pumps(wn, inputs, circulation_mode)
        fixed = not (
            list(wn.controls())
            or any(r.head_timeseries.pattern_name for _, r in wn.reservoirs())
            or any(p.speed_pattern_name for name, p in wn.pumps() if name not in scheduled)
        )
        # A fresh EPANET project must be able to reconstruct every FCV command.
        # Standalone INP valves retain their own settings in a continuous solve.
        ports = {f"V{side}_{mixer}" for mixer in inputs.tmv_order for side in ("H", "C")}
        can_restart = fixed and all(
            name in ports for name, valve in wn.valves() if valve.valve_type == "FCV"
        )
        return cls(
            hydraulic_length_scale=1.0,
            zero_fcv_mode="closed",
            tmv_fcv_control="single_regulated",
            circulation_mode=circulation_mode,
            tmv_temperature_mode="ordered_volume",
            tmv_demand_substeps=5 if fixed else 1,
            tmv_stream_max_iterations=200,
            hydraulic_failure_recovery="cold_restart_once" if can_restart else "none",
            hydraulic_isolated_reference="source_equilibrium" if can_restart else "none",
            hydraulic_reuse_circulation_reference=can_restart,
            # The hydraulic stepper checks the network and the effective requests again.
            stationary_zero_flow=can_restart and len(scheduled) == 1 and
                                 bool((inputs.patterns == 0).all(axis=1).any()),
        )

    def __post_init__(self):
        if (
            isinstance(self.tmv_demand_substeps, bool)
            or not isinstance(self.tmv_demand_substeps, int)
            or self.tmv_demand_substeps < 1
        ):
            raise ValueError("tmv_demand_substeps must be a positive integer.")
        if (
            isinstance(self.tmv_refinement_span_C, bool)
            or not np.isfinite(self.tmv_refinement_span_C)
            or self.tmv_refinement_span_C <= 0
        ):
            raise ValueError("tmv_refinement_span_C must be finite and positive.")
        if self.tmv_fcv_control not in {"dual", "single_regulated"}:
            raise ValueError("tmv_fcv_control must be dual or single_regulated.")
        if self.tmv_fcv_control == "single_regulated" and self.zero_fcv_mode != "closed":
            raise ValueError("Single-regulated TMVs require zero_fcv_mode=closed.")
        if self.hydraulic_recovery_order not in {"restart_first", "reference_first"}:
            raise ValueError("hydraulic_recovery_order must be restart_first or reference_first.")
        if self.hydraulic_reuse_circulation_reference is not None and not isinstance(
            self.hydraulic_reuse_circulation_reference, bool
        ):
            raise ValueError(
                "hydraulic_reuse_circulation_reference must be Boolean or None (automatic)."
            )
        if self.hydraulic_reuse_circulation_reference is True and (
            self.hydraulic_isolated_reference != "source_equilibrium"
            or self.hydraulic_recovery_order != "restart_first"
            or self.hydraulic_failure_recovery == "none"
        ):
            raise ValueError(
                "Circulation reference reuse requires source_equilibrium, restart_first and native recovery."
            )
        if self.hydraulic_isolated_reference not in {"none", "zero_demand", "source_equilibrium"}:
            raise ValueError(
                "hydraulic_isolated_reference must be none, zero_demand or source_equilibrium."
            )
        if self.hydraulic_isolated_reference != "none" and self.zero_fcv_mode != "closed":
            raise ValueError("Isolated reference requires zero_fcv_mode=closed.")
        if not isinstance(self.record_tmv_streams, bool):
            raise ValueError("record_tmv_streams must be Boolean.")
        if not isinstance(self.stationary_zero_flow, bool):
            raise ValueError("stationary_zero_flow must be Boolean.")
        if self.tmv_temperature_mode not in {
            "ordered_volume",
            "endpoint",
            "interval_stream",
            "upstream_volume",
            "upstream_hybrid",
        }:
            raise ValueError(
                "tmv_temperature_mode must be ordered_volume, endpoint, interval_stream, upstream_volume or upstream_hybrid."
            )
        if (
            not np.isfinite(self.tmv_hybrid_temperature_span_C)
            or self.tmv_hybrid_temperature_span_C <= 0
        ):
            raise ValueError("tmv_hybrid_temperature_span_C must be finite and positive.")
        if (
            isinstance(self.tmv_stream_max_iterations, bool)
            or not isinstance(self.tmv_stream_max_iterations, int)
            or self.tmv_stream_max_iterations < 1
        ):
            raise ValueError("tmv_stream_max_iterations must be a positive integer.")
        for value in (self.tmv_stream_fraction_tolerance, self.tmv_stream_temperature_tolerance_C):
            if not np.isfinite(value) or value <= 0:
                raise ValueError("Stream controller tolerances must be finite and positive.")
        if not np.isfinite(self.tmv_stream_relaxation) or not 0 < self.tmv_stream_relaxation <= 1:
            raise ValueError("tmv_stream_relaxation must lie in (0, 1].")
        if self.zero_fcv_mode not in {"active", "closed"}:
            raise ValueError("zero_fcv_mode must be active or closed.")
        check_circulation_mode(self.circulation_mode)
        if self.hydraulic_failure_recovery not in {"none", "cold_restart_once"}:
            raise ValueError("hydraulic_failure_recovery must be none or cold_restart_once.")
        if (
            isinstance(self.hydraulic_max_restarts, bool)
            or not isinstance(self.hydraulic_max_restarts, int)
            or self.hydraulic_max_restarts < 1
        ):
            raise ValueError("hydraulic_max_restarts must be a positive integer.")
        if (
            isinstance(self.hydraulic_max_restarts_per_step, bool)
            or not isinstance(self.hydraulic_max_restarts_per_step, int)
            or self.hydraulic_max_restarts_per_step < 1
        ):
            raise ValueError("hydraulic_max_restarts_per_step must be a positive integer.")
        for name in (
            "flow_absolute_tolerance_m3_s",
            "flow_relative_tolerance",
            "pressure_tolerance_m",
        ):
            if not np.isfinite(getattr(self, name)) or getattr(self, name) < 0:
                raise ValueError(f"{name} must be finite and nonnegative.")
        if (
            isinstance(self.max_internal_steps, bool)
            or int(self.max_internal_steps) != self.max_internal_steps
            or self.max_internal_steps < 1
        ):
            raise ValueError("max_internal_steps must be a positive integer.")
        if not 0 < self.hydraulic_accuracy < 1:
            raise ValueError("Hydraulic accuracy must lie in (0,1).")
        if self.hydraulic_interval_s is not None and (
            isinstance(self.hydraulic_interval_s, bool)
            or int(self.hydraulic_interval_s) != self.hydraulic_interval_s
            or self.hydraulic_interval_s < 1
        ):
            raise ValueError("hydraulic_interval_s must be None or a positive integer.")
        if not np.isfinite(self.hydraulic_length_scale) or self.hydraulic_length_scale < 1:
            raise ValueError("hydraulic_length_scale must be finite and at least one.")


@dataclass
class CoupledResults:
    results: object  # WNTR-compatible SI DataFrames at report times.
    temperatures: dict
    tmvs: pd.DataFrame
    pumps: pd.DataFrame
    heat: dict
    diagnostics: pd.DataFrame
    summary: dict
    network: object
    tmv_streams: pd.DataFrame | None = None

    def for_plotting(self, legend="Coupled"):
        """Keep the model's demand points and flow tolerance with the reports."""
        from .results import _plotting_data

        return _plotting_data(legend, self.results, self.temperatures, self.summary)


@dataclass(frozen=True)
class StepObservation:
    """Read-only callback view after a hydraulic solve and current node mixing.

    The network and mixer objects are live references: observers must not mutate
    them. Temperatures already include transport and heat over the previous
    interval. No thermal substep or transported parcel is rolled back.
    """

    time_s: float
    network: object
    hydraulics: object
    mixers: dict
    issues: tuple[str, ...]
    interval_diagnostics: dict | None = None
    substep_index: int = 0
    substeps: int = 1

    @property
    def feasible(self):
        return not self.issues


def _warning_key(message):
    return re.sub(r"At\s+\d+:\d+:\d+", "At [native time]", message)


class _OncePerWarning(logging.Filter):
    """Echo repeated native warnings once; every occurrence remains counted."""

    def __init__(self):
        super().__init__()
        self.thread = threading.get_ident()
        self.seen = set()

    def filter(self, record):
        if record.thread != self.thread or record.levelno != logging.WARNING:
            return True
        key = _warning_key(record.getMessage())
        if key in self.seen:
            return False
        self.seen.add(key)
        return True


def _feasibility(state, wn, required_pressures, options, requested_fcv_settings):
    problems, maximum_error = [], 0.0
    if any(
        not np.isfinite(value)
        for field in (
            "link_flow_m3_s",
            "node_head_m",
            "node_pressure_m",
            "node_demand_m3_s",
            "link_velocity_m_s",
        )
        for value in getattr(state, field).values()
    ):
        return (
            FeasibilityIssues(["nonfinite hydraulic state"]),
            float("inf"),
            float("inf"),
            float("-inf"),
        )

    def matches(actual, requested):
        nonlocal maximum_error
        difference = abs(actual - requested)
        maximum_error = max(maximum_error, difference)
        return (
            difference
            <= options.flow_absolute_tolerance_m3_s
            + options.flow_relative_tolerance * abs(requested)
        )

    for name, requested in requested_fcv_settings.items():
        if not matches(state.link_flow_m3_s[name], requested):
            problems.append(f"{name}: requested port flow not achieved")
    pump_error = 0.0
    for name, requested in state.pump_requests_m3_s.items():
        pump_error = max(pump_error, abs(state.link_flow_m3_s[name] - requested))
        if not matches(state.link_flow_m3_s[name], requested):
            problems.append(f"{name}: requested pump flow not achieved")
    for name, pipe in wn.pipes():
        if pipe.check_valve and state.link_flow_m3_s[name] < -options.flow_absolute_tolerance_m3_s:
            problems.append(f"{name}: reverse flow through a check valve")
    for name in wn.junction_name_list:
        incoming = outgoing = 0.0
        for link_name in wn.get_links_for_node(name):
            link, q = wn.get_link(link_name), state.link_flow_m3_s[link_name]
            signed = q if link.end_node_name == name else -q
            incoming += max(0, signed)
            outgoing += max(0, -signed)
        residual = abs(incoming - outgoing - state.node_demand_m3_s[name])
        if residual > options.flow_absolute_tolerance_m3_s + options.flow_relative_tolerance * max(
            incoming, outgoing
        ):
            problems.append(f"{name}: hydraulic mass balance not achieved")
    pressure_problems = []
    # EPANET owns valve/CV differential-head acceptance. Do not reinterpret
    # its converged status using a second THAPPS head-loss/deadband check.
    minimum = min((state.node_pressure_m[name] for name in wn.junction_name_list), default=0.0)
    if minimum < -options.pressure_tolerance_m:
        pressure_problems.append("negative pressure at a physical junction")
    for name, required in required_pressures.items():
        if (
            state.fixture_requests_m3_s[name] > 0
            and state.node_pressure_m[name] < required - options.pressure_tolerance_m
        ):
            pressure_problems.append(f"{name}: required fixture pressure not achieved")
    return FeasibilityIssues(problems, pressure_problems), maximum_error, pump_error, minimum


def _pump_hydraulic_power_W(context, state, name, pump, temperature):
    """Signed power transferred to the water at a hydraulic state, in W."""
    from .properties import get_property

    rho = get_property(temperature, "w_rho", context.interpolators)
    head = state.node_head_m[pump.end_node_name] - state.node_head_m[pump.start_node_name]
    return rho * context.gravity * state.link_flow_m3_s[name] * head


def run_coupled(
    wn,
    inputs,
    interpolators,
    *,
    duration_s=1800,
    time_step_s=DEFAULT_TIME_STEP_S,
    source_temperature_C=6,
    factor=AXIAL_CONVECTION_FACTOR,
    thermal_options=None,
    transport_options=None,
    coupling_options=None,
    tmv_modes=None,
    tmv_targets_C=None,
    minimum_fixture_pressure_m=None,
    note=print,
    progress=None,
    stop_when=None,
    result_sink=None,
    indicator_options=None,
    record_wall_history=None,
    observe_step=None,
    observe_arrivals=None,
):
    """Run the live controller, storing only the selected report-grid frames.

    At each native hydraulic time, read live inlet temperatures and set FCVs,
    solve hydraulics, then advance transport/heat over the returned interval.
    Thermal substeps remain internal and do not re-operate valves. Atmospheric
    EPANET tanks are not allowed: pressurised HWH storage uses pipe elements.

    Every separate-wall run records wetted-surface temperatures. If the
    indicator model uses that surface, the original cumulative TWPE and TLRP
    are recorded on the same grid. Legacy True is accepted as an assertion.

    If enabled indicator settings omit ``domains``, infer the distribution
    boundaries and final heater outlets from the network. Explicit settings
    take precedence. Unresolved roles are reported before the hydraulic run.

    An optional ``stop_when(StepObservation) -> bool`` is called at every solved
    hydraulic time, including zero. A true result stops before advancing again,
    saves that terminal state even off the report grid, and closes EPANET through
    the normal context-manager cleanup. The stop and report clocks stay
    on the native grid. An optional read-only observe_step callback also
    sees each intermediate coupled solve, with its physical time in seconds.
    observe_arrivals(histories, duration_s) receives transported node
    temperature changes (relative seconds, °C) in moving intervals before
    heat exchange. Observers must leave all supplied objects unchanged.
    """
    for hook in (observe_step, observe_arrivals):
        if hook is not None and not callable(hook):
            raise ValueError("Observers must be callable or None.")
    if (
        observe_arrivals is not None
        and (transport_options or TransportOptions()).advection_method != "sequential"
    ):
        raise ValueError("Arrival histories require sequential transport.")
    if stop_when is not None and not callable(stop_when):
        raise ValueError("stop_when must be callable or None.")
    if (
        isinstance(factor, (bool, np.bool_))
        or not isinstance(factor, (int, float, np.number))
        or not np.isfinite(factor)
        or factor < 0
    ):
        raise ValueError("factor must be finite and nonnegative.")
    validate_network_ids(inputs, wn)
    if indicator_options and indicator_options.get("enabled", True) and "domains" not in indicator_options:
        from .inputs import classify_network

        inferred = classify_network(wn, inputs)
        inferred.require_complete()
        indicator_options = dict(indicator_options, domains=inferred.domains)
        indicator_options.setdefault("reset_outlets", inferred.reset_outlets)
    if wn.tank_name_list:
        raise ValueError(
            "The coupled runner requires pressurised HWH pipe elements, not EPANET free-surface tanks."
        )
    schedule = sample_patterns(
        inputs.patterns, time_step_s, duration_s, note=note, compact=result_sink is not None
    )
    thermal_options = thermal_options or ThermalOptions.for_network(wn, inputs)
    transport_options = transport_options or TransportOptions()
    coupling_options = coupling_options or CouplingOptions.for_network(wn, inputs)
    if (
        coupling_options.tmv_temperature_mode in {"interval_stream", "upstream_hybrid"}
        or coupling_options.record_tmv_streams
    ):
        if transport_options.advection_method != "sequential":
            raise ValueError("Interval-stream control requires sequential transport.")
        if list(wn.controls()) or any(n.head_timeseries.pattern_name for _, n in wn.reservoirs()):
            raise ValueError(
                "Experimental interval-stream control requires no native controls or source-head patterns."
            )
        if any(
            p.speed_pattern_name for name, p in wn.pumps() if name not in inputs.patterns.columns
        ):
            raise ValueError(
                "Experimental interval-stream control requires pumps without unmanaged speed patterns."
            )
    if record_wall_history is not None and record_wall_history is not True:
        raise ValueError("Wall history is automatic and cannot be disabled.")
    if record_wall_history and not thermal_options.separate_pipe_wall:
        raise ValueError("Wall histories require separate_pipe_wall=True.")
    record_wall_history = thermal_options.separate_pipe_wall
    refine = bool(inputs.tmv_order) and coupling_options.tmv_demand_substeps > 1
    if refine:
        if (
            coupling_options.tmv_temperature_mode != "ordered_volume"
            or transport_options.advection_method != "sequential"
            or coupling_options.record_tmv_streams
        ):
            raise ValueError(
                "Demand refinement requires ordered-volume TMVs, sequential transport and no stream preview export."
            )
        if (
            list(wn.controls())
            or any(n.head_timeseries.pattern_name for _, n in wn.reservoirs())
            or any(p.speed_pattern_name for k, p in wn.pumps() if k not in inputs.patterns.columns)
        ):
            raise ValueError(
                "Demand refinement requires fixed boundary heads and no unmanaged pump or native controls."
            )
    fixtures = set(schedule.flows.columns) & set(wn.junction_name_list)
    fixture_columns = [i for i, k in enumerate(schedule.flows.columns) if k in fixtures]
    required = dict(minimum_fixture_pressure_m or {})
    if set(required) - fixtures:
        raise ValueError("Pressure requirements must reference fixture pattern IDs.")
    if not all(np.isfinite(value) and value >= 0 for value in required.values()):
        raise ValueError("Fixture pressure requirements must be finite nonnegative metres.")
    values = schedule.flows.to_numpy()
    if np.any((values > 0) & (values <= transport_options.zero_flow_tolerance_m3_s)):
        raise ValueError(
            "A prescribed flow is below the transport zero-flow tolerance; reduce that tolerance explicitly."
        )
    logger = logging.getLogger("wntr.epanet.toolkit")
    warning_filter = _OncePerWarning()
    logger.addFilter(warning_filter)
    indicator_tracker = None
    try:
        working = deepcopy(wn)
        working.options.hydraulic.accuracy = coupling_options.hydraulic_accuracy
        working.options.hydraulic.trials = max(working.options.hydraulic.trials, 200)
        with HydraulicStepper(
            working,
            schedule,
            detailed_status=True,
            numerical_length_scale=coupling_options.hydraulic_length_scale,
            boundary_links=tuple(inputs.pipes.index[inputs.pipes.element_type == "boundary"]),
            zero_fcv_mode=coupling_options.zero_fcv_mode,
            failure_recovery=coupling_options.hydraulic_failure_recovery,
            max_restarts=coupling_options.hydraulic_max_restarts,
            max_restarts_per_step=coupling_options.hydraulic_max_restarts_per_step,
            recovery_note=lambda message: emit(note, message),
            isolated_reference=coupling_options.hydraulic_isolated_reference,
            recovery_order=coupling_options.hydraulic_recovery_order,
            reuse_circulation_reference=coupling_options.hydraulic_reuse_circulation_reference,
            stationary_zero_flow=coupling_options.stationary_zero_flow,
        ) as hydraulic:
            network = hydraulic.wn
            if inputs.tmv_order and coupling_options.tmv_fcv_control == "single_regulated":
                hydraulic.configure_single_regulated_tmvs(
                    {n: tuple(row["supplies"]) for n, row in inputs.valves.iterrows()}
                )
            context = SimulationContext(
                network,
                inputs.pipes,
                duration_s,
                time_step_s,
                interpolators,
                factor,
                init_heat_tracking(network.link_name_list),
                source_temperature_C,
                thermal_options=thermal_options,
            )
            initialise_temperature(context, demand_nodes=inputs.patterns.columns)
            context.observe_arrivals = observe_arrivals
            if indicator_options and indicator_options.get("enabled", True):
                from .indicators import IndicatorTracker

                indicator_tracker = IndicatorTracker(context, indicator_options)
                context.indicators = indicator_tracker
            controller = TMVController(
                network,
                inputs,
                modes=tmv_modes,
                targets_C=tmv_targets_C,
                interpolators=interpolators,
                circulation_mode=coupling_options.circulation_mode,
                zero_flow_tolerance_m3_s=transport_options.zero_flow_tolerance_m3_s,
            )
            if hydraulic.pump_ids:
                emit(note, f"Circulation · {controller.circulation_mode} | {', '.join(sorted(hydraulic.pump_ids))}")
            from .temperature import initialise_flow_directions

            direction_setup = initialise_flow_directions(
                network, fixtures, tmv_names=controller.order
            )
            emit(
                note,
                f"TRANSPORT DIRECTIONS: {direction_setup['counts']}; initialized in {direction_setup['initialization_wall_s']:.3f} s; no hydraulic probes or per-step solves.",
            )
            volume_controller = None
            mode = coupling_options.tmv_temperature_mode
            if controller.order and mode in {
                "ordered_volume",
                "upstream_volume",
                "upstream_hybrid",
            }:
                sampler = (
                    OrderedVolumeControl if mode == "ordered_volume" else UpstreamVolumeControl
                )
                volume_controller = sampler(
                    controller, zero_flow_tolerance_m3_s=transport_options.zero_flow_tolerance_m3_s
                )
            hybrid_mode = bool(controller.order) and mode == "upstream_hybrid"
            previous_hydraulics = None
            if hybrid_mode:
                emit(
                    note,
                    "TMV CONTROL: upstream_hybrid; current hydraulic routes checked before acceptance; "
                    "route/pump switches, capped windows, branching flows and temperature fronts "
                    "use interval-stream control. No speculative heat or parcel movement is committed.",
                )
            elif isinstance(volume_controller, OrderedVolumeControl):
                emit(
                    note, "TMV control uses ordered inlet profiles with the current pump commands."
                )
            elif volume_controller:
                emit(
                    note,
                    "TMV CONTROL: optional upstream_volume approximation; each inlet samples "
                    "total mixer request x interval. One hierarchy pass; no stream iteration. "
                    "Review transient errors and sampling caps before using for design comparisons.",
                )
            # Managed FCVs must not also be reassigned by INP controls/rules.
            managed = {f"V{port}_{name}" for name in controller.order for port in ("H", "C")} | set(
                hydraulic.pump_ids
            )
            for _, control in network.controls():
                for action in control.actions():
                    if action.target()[0].name in managed:
                        raise ValueError(
                            "An INP control also targets a managed TMV/pump; express its operation in the network workbook."
                        )

            temperatures = dict(links=[], nodes=[])
            if record_wall_history:
                wall_pipes = {n: p for n, p in network.pipes() if p.thermal_kind == "pipe"}
                temperatures["inner"] = []
                if indicator_tracker is not None and indicator_tracker.use_surface:
                    temperatures.update(nowTWPE=[], nowLR=[])
            states, tmv_rows, pump_rows, diagnostics, stream_rows = [], [], [], [], []
            # Cumulative across report flushes. Share the indicator ledger when enabled.
            pump_energy_J = indicator_tracker.pump_energy_J if indicator_tracker is not None else {}
            pump_links = list(network.pumps())
            report_times = set(schedule.flows.index) if result_sink is None else None
            report_count = 0
            last_report_state = None

            def flush_reports():
                if result_sink is None or not states:
                    return
                result = SimulationResults()

                def frame(field):
                    return pd.DataFrame(
                        [getattr(s, field) for s in states],
                        index=pd.Index([s.time_s for s in states], name="time_s"),
                    )

                result.node = {
                    n: frame(f)
                    for n, f in [
                        ("demand", "node_demand_m3_s"),
                        ("pressure", "node_pressure_m"),
                        ("head", "node_head_m"),
                    ]
                }
                result.link = {
                    n: frame(f)
                    for n, f in [
                        ("flowrate", "link_flow_m3_s"),
                        ("velocity", "link_velocity_m_s"),
                        ("status", "link_status"),
                        ("setting", "fcv_setting_m3_s"),
                    ]
                }

                def indexed(rows):
                    return (
                        pd.DataFrame(rows).set_index(["time_s", "name"]) if rows else pd.DataFrame()
                    )

                batch = CoupledResults(
                    result,
                    temperatures,
                    indexed(tmv_rows),
                    indexed(pump_rows),
                    context.q_dics,
                    pd.DataFrame(diagnostics).set_index("time_s"),
                    dict(
                        status="PASS_COUPLED" if not warning_counts else "HYDRAULIC_INFEASIBILITY",
                        numerical_options={"transport": asdict(transport_options)},
                        richardson_diagnostic={"interfaces": []},
                    ),
                    network,
                    pd.DataFrame(stream_rows),
                )
                result_sink.append(batch)
                states.clear()
                tmv_rows.clear()
                pump_rows.clear()
                diagnostics.clear()
                stream_rows.clear()
                for rows in temperatures.values():
                    rows.clear()
                for record in context.q_dics.values():
                    for field in (
                        "heat_flow",
                        "radial_heat_transferred",
                        "net_heat_change",
                        "heater_heat_added",
                        "radial_reversals_J",
                    ):
                        if field in record:
                            record[field].clear()

            names = [
                name for name, pipe in network.pipes() if pipe.thermal_kind in {"pipe", "heater"}
            ]
            context.q_dics = {name: context.q_dics[name] for name in names}
            pending = {name: [0.0, 0.0, 0.0] for name in names}  # net, radial-out, heater
            cancelled_radial = {}
            totals = dict(
                internal_hydraulic_solves=0,
                tmv_demand_intervals_checked=0,
                tmv_refined_intervals=0,
                tmv_extra_intervals=0,
                thermal_transport_steps=0,
                transport_front_events=0,
                heat_substeps=0,
                rejected_heat_substeps=0,
                infeasible_states=0,
                maximum_node_flow_imbalance_m3_s=0.0,
                maximum_discarded_flow_m3_s=0.0,
                maximum_heat_balance_residual_J=0.0,
                stream_controller_previews=0,
                stream_controller_wall_s=0.0,
                maximum_stream_controller_iterations=0,
                stream_hydraulic_delivery_offset_intervals=0,
                maximum_stream_preview_actual_target_error_C=0.0,
                maximum_stream_preview_requested_split_error_C=None,
                maximum_stream_preview_hydraulic_temperature_offset_C=None,
                flow_resolution_limited_tmv_intervals=0,
                maximum_flow_resolution_temperature_residual_C=0.0,
                upstream_volume_controller_wall_s=0.0,
            )
            hybrid_statistics = dict(
                fast_intervals=0,
                stream_fallback_intervals=0,
                approximate_fast_fallback_intervals=0,
                approximate_fallback_examples=[],
                reasons={},
                fallback_examples=[],
                temperature_span_trigger_C=coupling_options.tmv_hybrid_temperature_span_C,
                selection_wall_s=0.0,
            )
            warning_counts, failures, richardson_records = {}, [], {}
            previous_report_time = 0
            interval_min_pressure = float("inf")
            interval_flow_error = interval_pump_error = 0.0
            interval_solves = interval_heat_steps = interval_transport_steps = 0
            interval_front_events = interval_rejected_heat_steps = 0

            # EPANET's native time is integral. Resolve a changing valve split at
            # fixed external requests, then advance the native clock exactly once.
            part, parts = 0, 1
            while True:
                epoch = hydraulic.time_s
                is_report_time = part == 0 and (
                    epoch in report_times
                    if report_times is not None
                    else epoch % schedule.time_step_s == 0 or epoch == schedule.duration_s
                )
                position = schedule.flows.index.searchsorted(epoch, side="right") - 1
                requests = schedule.flows.iloc[position]
                stream_record = None
                hybrid_record = None
                preview_duration = hydraulic.interval_limit(
                    maximum_interval_s=coupling_options.hydraulic_interval_s
                )
                if volume_controller and not hybrid_mode:
                    from time import perf_counter

                    volume_started = perf_counter()
                    result = None
                    if part == 0:
                        parts = 1
                        # A pump command alone must never activate TMV refinement.
                        if (
                            refine
                            and preview_duration
                            and any(values[position, col] > 0 for col in fixture_columns)
                        ):
                            totals["tmv_demand_intervals_checked"] += 1
                            result = volume_controller.calculate(
                                requests,
                                preview_duration,
                                prior_state=previous_hydraulics,
                                refine_span_C=coupling_options.tmv_refinement_span_C,
                            )
                            if result is None:
                                parts = coupling_options.tmv_demand_substeps
                                totals["tmv_refined_intervals"] += 1
                                totals["tmv_extra_intervals"] += parts - 1
                    if result is None:
                        result = volume_controller.calculate(
                            requests, preview_duration / parts, prior_state=previous_hydraulics
                        )
                    settings, mixers = result
                    totals["upstream_volume_controller_wall_s"] += perf_counter() - volume_started
                else:
                    settings, mixers = controller.calculate(
                        requests,
                        commit=not hybrid_mode
                        and (
                            coupling_options.tmv_temperature_mode == "endpoint"
                            or not preview_duration
                        ),
                    )
                recoveries_before_solve = len(hydraulic.recovery_events)
                try:
                    if hybrid_mode:
                        state, settings, mixers, stream_record, hybrid_record = solve_hybrid_step(
                            volume_controller,
                            hydraulic,
                            context,
                            requests,
                            preview_duration,
                            prior_state=previous_hydraulics,
                            transport_options=transport_options,
                            options=coupling_options,
                            feasibility=lambda state, settings: _feasibility(
                                state, network, required, coupling_options, settings
                            ),
                        )
                        if preview_duration:
                            key = (
                                "stream_fallback_intervals"
                                if hybrid_record["used_stream_fallback"]
                                else "fast_intervals"
                            )
                            hybrid_statistics[key] += 1
                            if hybrid_record.get("approximate_fast_fallback"):
                                hybrid_statistics["approximate_fast_fallback_intervals"] += 1
                                if len(hybrid_statistics["approximate_fallback_examples"]) < 20:
                                    hybrid_statistics["approximate_fallback_examples"].append(
                                        dict(
                                            time_s=epoch,
                                            route_correction_solves=hybrid_record[
                                                "route_correction_solves"
                                            ],
                                            unresolved_stream_iterations=hybrid_record[
                                                "unresolved_stream_iterations"
                                            ],
                                            guard_reasons=hybrid_record[
                                                "approximate_guard_reasons"
                                            ],
                                        )
                                    )
                                    # Retain only three full fixed-point traces per run.
                                    # Later failures still contribute to the existing counters.
                                    if len(hybrid_statistics["approximate_fallback_examples"]) <= 3:
                                        hybrid_statistics["approximate_fallback_examples"][-1][
                                            "stream_controller_failure"
                                        ] = hybrid_record.get("stream_failure_diagnostics")
                                    failure = hybrid_record.get("stream_failure_diagnostics", {})
                                    trace = failure.get("iteration_trace", [])
                                    last = trace[-1] if trace else {}
                                    emit(
                                        note,
                                        f"TMV HYBRID: t={epoch:g} s; interval-stream did not converge "
                                        f"after {hybrid_record['unresolved_stream_iterations']} trials; "
                                        f"fraction residual={last.get('maximum_fraction_residual')}; "
                                        f"temperature residual={last.get('maximum_reachable_target_error_C')} C; "
                                        f"worst TMV={last.get('worst_temperature_tmv')}; "
                                        "using route-corrected fast approximation; thermal convergence remains unresolved.",
                                    )
                            hybrid_statistics["selection_wall_s"] += hybrid_record["elapsed_s"] - (
                                stream_record["elapsed_s"] if stream_record else 0.0
                            )
                            if hybrid_record["used_stream_fallback"]:
                                for reason in hybrid_record["reasons"]:
                                    hybrid_statistics["reasons"][reason] = (
                                        hybrid_statistics["reasons"].get(reason, 0) + 1
                                    )
                                if len(hybrid_statistics["fallback_examples"]) < 20:
                                    hybrid_statistics["fallback_examples"].append(
                                        dict(
                                            time_s=epoch,
                                            reasons=hybrid_record["reasons"],
                                            affected_ports=hybrid_record["affected_ports"],
                                        )
                                    )
                                    emit(
                                        note,
                                        f"TMV HYBRID: t={epoch:g} s; interval-stream fallback; "
                                        + ", ".join(hybrid_record["reasons"])
                                        + ".",
                                    )
                    elif (
                        controller.order
                        and coupling_options.tmv_temperature_mode == "interval_stream"
                        and preview_duration
                    ):
                        state, settings, mixers, stream_record = solve_stream_step(
                            controller,
                            hydraulic,
                            context,
                            requests,
                            preview_duration,
                            transport_options=transport_options,
                            options=coupling_options,
                            feasibility=lambda state, settings: _feasibility(
                                state, network, required, coupling_options, settings
                            ),
                        )
                    else:
                        state = hydraulic.solve_checked(
                            settings,
                            pump_requests_m3_s=(
                                controller.pump_requests
                                if coupling_options.circulation_mode
                                in {"demand_compensated", "idle_only"}
                                else None
                            ),
                            feasibility=lambda state, settings: _feasibility(
                                state, network, required, coupling_options, settings
                            ),
                        )
                except HydraulicConvergenceError as exc:
                    exc.diagnostics.setdefault(
                        "requested_tmv_states",
                        {name: asdict(value) for name, value in mixers.items()},
                    )
                    exc.diagnostics.setdefault(
                        "circulation_control", controller.pump_controls.copy()
                    )
                    if hydraulic.recovery_events:
                        exc.diagnostics["hydraulic_recovery_events"] = hydraulic.recovery_events
                    if hydraulic.reference_events:
                        exc.diagnostics["hydraulic_pressure_reference_events"] = (
                            hydraulic.reference_events
                        )
                    raise
                previous_hydraulics = state
                flows, _ = clean_flows(
                    network,
                    state.link_flow_m3_s,
                    transport_options,
                    demands_m3_s=state.node_demand_m3_s,
                )
                prepare_packages(context, flows)
                if (
                    not (stream_record and stream_record["rows"])
                    and preview_duration
                    and coupling_options.record_tmv_streams
                ):
                    from time import perf_counter

                    preview_started = perf_counter()
                    _, rows, error, preview = measure_stream_step(
                        controller,
                        context,
                        state,
                        mixers,
                        preview_duration,
                        transport_options=transport_options,
                    )
                    previous_record = stream_record or dict(
                        native_solves=1, iterations=0, previews=0, elapsed_s=0.0
                    )
                    stream_record = dict(
                        previous_record,
                        previews=previous_record["previews"] + 1,
                        elapsed_s=previous_record["elapsed_s"] + perf_counter() - preview_started,
                        rows=rows,
                        preview=preview,
                        maximum_reachable_target_error_C=error,
                    )
                physical_time = epoch + preview_duration * part / parts if part else epoch
                solves = stream_record["native_solves"] if stream_record else 1
                totals["internal_hydraulic_solves"] += solves
                interval_solves += solves
                if stream_record:
                    totals["stream_controller_previews"] += stream_record["previews"]
                    totals["stream_controller_wall_s"] += stream_record["elapsed_s"]
                    totals["maximum_stream_controller_iterations"] = max(
                        totals["maximum_stream_controller_iterations"], stream_record["iterations"]
                    )
                    totals["maximum_stream_preview_actual_target_error_C"] = max(
                        totals["maximum_stream_preview_actual_target_error_C"],
                        stream_record.get("maximum_reachable_target_error_C", 0.0),
                    )
                    for key, field in [
                        (
                            "maximum_stream_preview_requested_split_error_C",
                            "maximum_requested_split_target_error_C",
                        ),
                        (
                            "maximum_stream_preview_hydraulic_temperature_offset_C",
                            "maximum_hydraulic_delivery_temperature_offset_C",
                        ),
                    ]:
                        value = stream_record.get(field)
                        if value is not None:
                            previous = totals[key]
                            totals[key] = value if previous is None else max(previous, value)
                    if stream_record.get("achieved_target_within_controller_tolerance") is False:
                        totals["stream_hydraulic_delivery_offset_intervals"] += 1

                for message in state.warnings:
                    key = _warning_key(message)
                    warning_counts[key] = warning_counts.get(key, 0) + 1
                problems, flow_error, pump_error, minimum_pressure = _feasibility(
                    state, network, required, coupling_options, settings
                )
                for event in hydraulic.recovery_events[recoveries_before_solve:]:
                    if "stream_controller_iteration" in event or event.get("hybrid_fast_trial"):
                        continue
                    event["coupled_time_s"] = physical_time
                    event["original_failure"]["diagnostics"]["requested_tmv_states"] = {
                        name: asdict(value) for name, value in mixers.items()
                    }
                    event["original_failure"]["diagnostics"]["circulation_control"] = (
                        controller.pump_controls.copy()
                    )
                    if event.get("strategy") == "native_forward_seed":
                        event["final_state_physical_check_issues"] = list(problems)
                        continue
                    event["physical_check_issues"] = list(problems)
                    event["outcome"] = (
                        "CONVERGED_WITH_DIAGNOSTICS" if problems else "CONVERGED_FEASIBLE"
                    )
                    event["maximum_port_flow_error_Lmin"] = flow_error * 60000
                    event["maximum_pump_flow_error_Lmin"] = pump_error * 60000
                interval_min_pressure = min(interval_min_pressure, minimum_pressure)
                interval_flow_error = max(interval_flow_error, flow_error)
                interval_pump_error = max(interval_pump_error, pump_error)
                if problems:
                    totals["infeasible_states"] += 1
                    if len(failures) < 20:
                        failures.append(dict(time_s=physical_time, issues=problems))

                if (
                    is_report_time
                    or observe_step is not None
                    or (stop_when is not None and not part)
                ):
                    flows, _ = clean_flows(
                        network,
                        state.link_flow_m3_s,
                        transport_options,
                        demands_m3_s=state.node_demand_m3_s,
                    )
                    refresh_flowing_nodes(context, flows, _routing(context, flows))
                stop_requested = False
                if observe_step is not None or (stop_when is not None and not part):
                    observation = StepObservation(
                        physical_time,
                        network,
                        replace(state, time_s=physical_time) if part else state,
                        mixers,
                        tuple(problems),
                        interval_diagnostics=dict(
                            previous_interval_heat_substeps=interval_heat_steps,
                            previous_interval_rejected_heat_substeps=interval_rejected_heat_steps,
                            hydraulic_solves_total=totals["internal_hydraulic_solves"],
                            tmv_previews_total=totals.get("stream_controller_previews", 0),
                        ),
                        substep_index=part,
                        substeps=parts,
                    )
                    if observe_step is not None:
                        observe_step(observation)
                if stop_when is not None and not part:
                    decision = stop_when(observation)
                    if not isinstance(decision, (bool, np.bool_)):
                        raise ValueError("stop_when must return a Boolean.")
                    stop_requested = bool(decision)
                if is_report_time or stop_requested:
                    if indicator_tracker is not None:
                        indicator_tracker.sample(epoch)
                    states.append(state)
                    report_count += 1
                    last_report_state = state
                    temperatures["links"].append({n: p.temperature for n, p in network.links()})
                    temperatures["nodes"].append({n: p.temperature for n, p in network.nodes()})
                    if record_wall_history:
                        # The state at epoch includes all accepted intervals up to epoch.
                        # The displayed mean is never used to reconstruct either integral.
                        temperatures["inner"].append(
                            {n: p.temperature_s_in for n, p in wall_pipes.items()}
                        )
                        if "nowTWPE" in temperatures:
                            temperatures["nowTWPE"].append(
                                {n: indicator_tracker.twpe[n] / 3600 for n in wall_pipes}
                            )
                            temperatures["nowLR"].append(
                                {n: indicator_tracker.tlrp_location[n] for n in wall_pipes}
                            )
                    report_dt = epoch - previous_report_time
                    for name in names:
                        net, radial, heater = pending[name]
                        update_heat(
                            context.q_dics,
                            name,
                            radial / report_dt if report_dt else 0,
                            net,
                            report_dt,
                        )
                        if network.get_link(name).thermal_kind == "heater":
                            record = context.q_dics[name]
                            record.setdefault("heater_heat_added", []).append(heater)
                            record["sum_heater"] = record.get("sum_heater", 0.0) + heater
                        pending[name] = [0.0, 0.0, 0.0]
                    # Signed interval heat is unchanged. Restore the equal
                    # gain and loss that cancel within one report.
                    for name, amount in cancelled_radial.items():
                        record = context.q_dics[name]
                        record.setdefault("radial_reversals_J", {})[float(epoch)] = float(amount)
                        record["sum_pos"] += amount
                        record["sum_neg"] -= amount
                    cancelled_radial.clear()
                    for name, mixer in mixers.items():
                        row = dict(time_s=epoch, **asdict(mixer))
                        hot, cold = f"VH_{name}", f"VC_{name}"
                        qh, qc = (
                            state.link_flow_m3_s[hot],
                            state.link_flow_m3_s[cold],
                        )
                        total = max(0, qh) + max(0, qc)
                        row.update(
                            hot_actual_m3_s=qh,
                            cold_actual_m3_s=qc,
                            hot_status=state.link_status[hot],
                            cold_status=state.link_status[cold],
                            actual_port_mixed_T_C=(
                                mixed_temperature(
                                    mixer.hot_inlet_T_C,
                                    mixer.cold_inlet_T_C,
                                    max(0, qh),
                                    max(0, qc),
                                    interpolators=interpolators,
                                )
                                if total > coupling_options.flow_absolute_tolerance_m3_s
                                else None
                            ),
                            node_mixed_T_C=network.get_node(name).temperature,
                        )
                        if volume_controller:
                            # Sampled control inputs predict a split; they do not
                            # measure the stream actually crossing the FCVs.
                            row["actual_port_mixed_T_C"] = None
                        if stream_record and stream_record["rows"]:
                            measured = next(r for r in stream_record["rows"] if r["name"] == name)
                            row["actual_port_mixed_T_C"] = measured["inlet_balance_mean_T_C"]
                        tmv_rows.append(row)
                    for name, requested in state.pump_requests_m3_s.items():
                        pump = network.get_link(name)
                        pump_rows.append(
                            dict(
                                time_s=epoch,
                                name=name,
                                requested_flow_m3_s=requested,
                                achieved_flow_m3_s=state.link_flow_m3_s[name],
                                status=state.link_status[name],
                                head_gain_m=state.node_head_m[pump.end_node_name]
                                - state.node_head_m[pump.start_node_name],
                                return_inlet_T_C=network.get_node(pump.start_node_name).temperature,
                                hydraulic_power_W=(
                                    0.0 if state.link_status[name] == "CLOSED"
                                    else _pump_hydraulic_power_W(
                                        context, state, name, pump, network.get_node(pump.start_node_name).temperature
                                    )
                                ),
                                hydraulic_energy_J=pump_energy_J.get(name, 0.0),
                                **controller.pump_controls.get(name, {}),
                            )
                        )
                    diagnostics.append(
                        dict(
                            time_s=epoch,
                            tmv_substeps_next_interval=parts if preview_duration else 0,
                            internal_hydraulic_solves=interval_solves,
                            heat_substeps=interval_heat_steps,
                            transport_steps=interval_transport_steps,
                            transport_front_events=interval_front_events,
                            rejected_heat_substeps=interval_rejected_heat_steps,
                            minimum_network_pressure_m=interval_min_pressure,
                            maximum_flow_error_m3_s=interval_flow_error,
                            maximum_pump_flow_error_m3_s=interval_pump_error,
                            snapshot_feasible=not problems,
                            water_package_count=sum(
                                len(network.get_link(n).packages) for n in names
                            ),
                            maximum_packages_per_link=max(
                                (len(network.get_link(n).packages) for n in names),
                                default=0,
                            ),
                            stream_controller_iterations=stream_record["iterations"]
                            if stream_record
                            else 0,
                            tmv_control_path=(
                                "approximate_fast_fallback"
                                if hybrid_record and hybrid_record.get("approximate_fast_fallback")
                                else "interval_stream_fallback"
                                if hybrid_record and hybrid_record["used_stream_fallback"]
                                else "upstream_volume"
                                if hybrid_mode
                                else coupling_options.tmv_temperature_mode
                            ),
                            tmv_hybrid_fallback_reasons=(
                                ",".join(hybrid_record["reasons"]) if hybrid_record else ""
                            ),
                            tmv_hybrid_stream_fallback_intervals=(
                                hybrid_statistics["stream_fallback_intervals"] if hybrid_mode else 0
                            ),
                            tmv_hybrid_approximate_fallback_intervals=(
                                hybrid_statistics["approximate_fast_fallback_intervals"]
                                if hybrid_mode
                                else 0
                            ),
                            isolated_pressure_reference=state.pressure_reference is not None,
                            source_equilibrium_reference=bool(
                                state.pressure_reference
                                and state.pressure_reference.get("source_equilibrium_validated")
                            ),
                            reference_exchange_Lmin=(
                                state.pressure_reference["maximum_exchange_m3_s"] * 60000
                                if state.pressure_reference
                                else 0.0
                            ),
                        )
                    )
                    if progress is not None:
                        progress(dict(diagnostics[-1]))
                    previous_report_time = epoch
                    interval_solves = interval_heat_steps = interval_transport_steps = 0
                    interval_front_events = interval_rejected_heat_steps = 0
                    interval_min_pressure = float("inf")
                    interval_flow_error = interval_pump_error = 0.0
                    if result_sink is not None and len(states) >= result_sink.chunk_frames:
                        flush_reports()
                if result_sink is not None:
                    result_sink.save_events(hydraulic.recovery_events, "native_recovery")
                    result_sink.save_events(hydraulic.reference_events, "pressure_reference")
                if stop_requested:
                    emit(note, f"SIMULATION: Stop condition met at t={epoch:g} s.")
                    break
                if part + 1 < parts:
                    step = preview_duration / parts
                    part += 1
                    interval_end = epoch + preview_duration * part / parts
                else:
                    step = hydraulic.advance(
                        maximum_interval_s=coupling_options.hydraulic_interval_s
                    )
                    if parts > 1:
                        if step != preview_duration:
                            raise RuntimeError("The native clock changed during TMV refinement.")
                        step = preview_duration / parts
                    part = 0
                    interval_end = hydraulic.time_s
                if step == 0:
                    break
                if stream_record:
                    if step != preview_duration:
                        raise RuntimeError(
                            "Native hydraulic interval differs from the stream preview; no thermal interval was committed."
                        )
                    limited = [r for r in stream_record["rows"] if r.get("flow_resolution_limited")]
                    totals["flow_resolution_limited_tmv_intervals"] += len(limited)
                    totals["maximum_flow_resolution_temperature_residual_C"] = max(
                        totals["maximum_flow_resolution_temperature_residual_C"],
                        max((abs(r["target_residual_C"]) for r in limited), default=0.0),
                    )
                    if coupling_options.record_tmv_streams:
                        for row in stream_record["rows"]:
                            row["end_time_s"] = epoch + step
                            stream_rows.append(row)
                if totals["internal_hydraulic_solves"] >= coupling_options.max_internal_steps:
                    raise RuntimeError("Coupled internal-step limit reached.")
                flows, _ = clean_flows(
                    network,
                    state.link_flow_m3_s,
                    transport_options,
                    demands_m3_s=state.node_demand_m3_s,
                )
                if coupling_options.diagnose_suppressed_convection:
                    for candidate in suppressed_convection_diagnostics(
                        context, flows, link_status=state.link_status
                    ):
                        key = (
                            candidate["junction"],
                            candidate["pipe_a"],
                            candidate["pipe_b"],
                            candidate["flow_state"],
                        )
                        record = richardson_records.setdefault(
                            key,
                            dict(
                                junction=key[0],
                                pipe_a=key[1],
                                pipe_b=key[2],
                                flow_state=key[3],
                                minimum_Ri=float("inf"),
                                maximum_Ri=0.0,
                                evaluated_time_s=0.0,
                                flagged_time_s=0.0,
                                model_enabled_sampled_time_s=0.0,
                                omitted_sampled_time_s=0.0,
                                first_flag_time_s=None,
                                maximum_temperature_difference_C=0.0,
                            ),
                        )
                        record["minimum_Ri"] = min(record["minimum_Ri"], candidate["richardson"])
                        record["maximum_Ri"] = max(record["maximum_Ri"], candidate["richardson"])
                        record["evaluated_time_s"] += step
                        record["maximum_temperature_difference_C"] = max(
                            record["maximum_temperature_difference_C"],
                            candidate["temperature_difference_C"],
                        )
                        if candidate["flagged"]:
                            record["flagged_time_s"] += step
                            record[
                                (
                                    "model_enabled_sampled_time_s"
                                    if candidate["exchange_enabled"]
                                    else "omitted_sampled_time_s"
                                )
                            ] += step
                            if record["first_flag_time_s"] is None:
                                record["first_flag_time_s"] = physical_time
                summary = advance_thermal_interval(
                    context,
                    state.link_flow_m3_s,
                    state.node_demand_m3_s,
                    step,
                    options=transport_options,
                    link_status=state.link_status,
                )
                if indicator_tracker is not None:
                    indicator_tracker.end_interval(summary, state, step, end_time_s=interval_end)
                else:
                    for pump_name, device in pump_links:
                        power_W = _pump_hydraulic_power_W(context, state, pump_name, device, device.temperature)
                        pump_energy_J[pump_name] = pump_energy_J.get(pump_name, 0.0) + power_W * step
                for name in names:
                    pending[name][0] += summary.net_heat_J[name]
                    radial = summary.radial_heat_out_J[name]
                    if pending[name][1] * radial < 0:
                        overlap = min(abs(pending[name][1]), abs(radial))
                        cancelled_radial[name] = cancelled_radial.get(name, 0.0) + overlap
                        if indicator_tracker is not None:
                            indicator_tracker.record_radial_reversal(name, pending[name][1], radial)
                    pending[name][1] += radial
                    pending[name][2] += summary.heater_heat_J.get(name, 0.0)
                totals["thermal_transport_steps"] += summary.transport_steps
                totals["transport_front_events"] += summary.transport_events
                totals["heat_substeps"] += summary.heat_substeps
                totals["rejected_heat_substeps"] += summary.rejected_heat_substeps
                interval_heat_steps += summary.heat_substeps
                interval_transport_steps += summary.transport_steps
                interval_front_events += summary.transport_events
                interval_rejected_heat_steps += summary.rejected_heat_substeps
                totals["maximum_node_flow_imbalance_m3_s"] = max(
                    totals["maximum_node_flow_imbalance_m3_s"],
                    summary.maximum_node_flow_imbalance_m3_s,
                )
                totals["maximum_discarded_flow_m3_s"] = max(
                    totals["maximum_discarded_flow_m3_s"],
                    summary.maximum_discarded_flow_m3_s,
                )
                totals["maximum_heat_balance_residual_J"] = max(
                    totals["maximum_heat_balance_residual_J"],
                    summary.maximum_heat_balance_residual_J,
                )
            emit(
                note,
                "SIMULATION: Time integration complete; assembling hydraulic and thermal result tables...",
            )
            flush_reports()
            result = SimulationResults()

            def frame(attribute):
                return pd.DataFrame(
                    [getattr(s, attribute) for s in states],
                    index=pd.Index([s.time_s for s in states], name="time_s"),
                )

            result.node = (
                {}
                if result_sink is not None
                else {
                    "demand": frame("node_demand_m3_s"),
                    "pressure": frame("node_pressure_m"),
                    "head": frame("node_head_m"),
                }
            )
            result.link = (
                {}
                if result_sink is not None
                else {
                    "flowrate": frame("link_flow_m3_s"),
                    "velocity": frame("link_velocity_m_s"),
                    "status": frame("link_status"),
                    "setting": frame("fcv_setting_m3_s"),
                }
            )

            def indexed(rows):
                return pd.DataFrame(rows).set_index(["time_s", "name"]) if rows else pd.DataFrame()

            guarded_mixers = (
                hydraulic._tmv_fcv_control is not None
                and coupling_options.hydraulic_failure_recovery != "none"
            )
            summary = dict(
                status="PASS_COUPLED" if not warning_counts else "HYDRAULIC_INFEASIBILITY",
                hydraulic_acceptance="epanet",
                hydraulic_status_basis=(
                    "Native warnings with physical checks on active mixer warning recovery"
                    if guarded_mixers else "native warnings; custom residual checks are diagnostic only"
                ),
                hydraulic_diagnostic_states=totals["infeasible_states"],
                hydraulic_diagnostic_examples=failures,
                extra_hydraulic_checks=(
                    "validate_mixer_warning_recovery" if guarded_mixers else "diagnostic_only"
                ),
                legacy_stop_on_infeasible_ignored=bool(coupling_options.stop_on_infeasible),
                live_temperature_tmv_controller=True,
                tmv_temperature_mode=coupling_options.tmv_temperature_mode,
                ordered_volume_diagnostics=(
                    volume_controller.diagnostics
                    if isinstance(volume_controller, OrderedVolumeControl)
                    else None
                ),
                upstream_volume_sampling=(
                    volume_controller.statistics if volume_controller else None
                ),
                upstream_hybrid=(hybrid_statistics if hybrid_mode else None),
                tmv_stream_interval_history_saved=coupling_options.record_tmv_streams,
                child_to_parent_aggregation=True,
                central_circulation_included=True,
                circulation_control_mode=coupling_options.circulation_mode,
                tmv_fcv_control_mode=coupling_options.tmv_fcv_control,
                tmv_fcv_control_statistics=(
                    deepcopy(hydraulic._tmv_fcv_control.statistics)
                    if hydraulic._tmv_fcv_control
                    else None
                ),
                hydraulic_restart_count=len(hydraulic.recovery_events),
                hydraulic_restart_budget_scope="physical_hydraulic_time",
                hydraulic_max_restarts_per_step=hydraulic.max_restarts_per_step,
                maximum_hydraulic_restarts_at_one_time=hydraulic.maximum_restarts_at_one_time,
                hydraulic_recovery_order=hydraulic.recovery_order,
                hydraulic_reuse_circulation_reference=hydraulic.reuse_circulation_reference,
                hydraulic_circulation_reference_reuses=hydraulic.circulation_reference_reuses,
                hydraulic_recovery_timing=dict(
                    hydraulic.recovery_timing,
                    interpretation="Inclusive wall times; native attempt time overlaps restart time. Do not sum.",
                ),
                hydraulic_recovery_events=hydraulic.recovery_events,
                hydraulic_pressure_reference_count=hydraulic.reference_solve_count,
                hydraulic_reference_component_solves=hydraulic.reference_component_solve_count,
                source_equilibrium_reference_validated=(
                    True
                    if hydraulic.reference_solve_count
                    and coupling_options.hydraulic_isolated_reference == "source_equilibrium"
                    else None
                ),
                hydraulic_pressure_reference_events=hydraulic.reference_events,
                maximum_pressure_reference_exchange_Lmin=hydraulic.maximum_reference_exchange_m3_s
                * 60000,
                isolated_absolute_pressure_validated=False
                if hydraulic.reference_solve_count
                else None,
                tmv_mixing_rule="inlet rho*cp weighted, consistent with junction transport",
                duration_s=int(last_report_state.time_s),
                requested_duration_s=schedule.duration_s,
                fixture_ids=[n for n in inputs.patterns if n in network.junction_name_list],
                time_step_s=schedule.time_step_s,
                terminated_early=int(last_report_state.time_s) < schedule.duration_s,
                stop_condition_met=stop_requested,
                termination_reason=(
                    "stop_condition" if stop_requested else "maximum_duration_reached"
                ),
                report_frames=report_count,
                internal_temperature_histories_saved=False,
                native_status_source=(
                    "EPANET full status report and validated isolated active sets"
                    if hydraulic.reference_solve_count
                    else "EPANET full status report"
                ),
                numerical_options=dict(
                    axial_convection_factor=float(factor),
                    thermal=asdict(thermal_options),
                    transport=asdict(transport_options),
                    coupling=asdict(coupling_options),
                ),
                warning_counts=warning_counts,
                failure_examples=failures,
                closed_fcv_blocks_axial_buoyancy=True,
                closed_cv_blocks_axial_buoyancy_at_pipe_end=True,
                axial_convection_rule=(
                    "stagnant_or_flowing_with_Ri_above_threshold"
                    if thermal_options.axial_convection_mode == "richardson"
                    else "both_connected_elements_stagnant"
                ),
                transport_heat_sequence=(
                    "full displacement, merging, then fixed-layout adaptive heat exchange"
                    if transport_options.advection_method == "sequential"
                    else "residence-limited half-heat/advection/half-heat comparison reference"
                ),
                richardson_diagnostic=dict(
                    enabled=coupling_options.diagnose_suppressed_convection,
                    criterion=f"Ri > {thermal_options.richardson_threshold:g} and eligible orientation",
                    convection_mode=thermal_options.axial_convection_mode,
                    threshold=thermal_options.richardson_threshold,
                    scope="Inter-link hydraulic-interval-start samples; thermal eligibility is recomputed during heat integration, including enabled internal parcel interfaces",
                    sampling="start of each hydraulic interval",
                    interfaces=list(richardson_records.values()),
                ),
                **totals,
            )
            summary["transport_check_valve_guard"] = deepcopy(
                getattr(context, "transport_check_valve_guard", {})
            )
            flagged = [row for row in richardson_records.values() if row["flagged_time_s"] > 0]
            if volume_controller and volume_controller.statistics["capped_samples"]:
                stats = volume_controller.statistics
                emit(
                    note,
                    f"TMV SAMPLING: {stats['capped_samples']}/{stats['samples']} inlet windows "
                    f"capped; minimum coverage={stats['minimum_coverage']:.1%}. "
                    "See upstream_volume_sampling in the run summary.",
                )
            if note and flagged:
                if thermal_options.axial_convection_mode == "richardson":
                    note(
                        f"NOTE: {len(flagged)} flowing interfaces met Ri > {thermal_options.richardson_threshold:g} at sampled hydraulic states. Ri-based axial convection is enabled; thermal eligibility is re-evaluated during heat substeps. See richardson_diagnostic in the result summary."
                    )
                else:
                    note(
                        f"NOTE: {len(flagged)} flowing interfaces met the diagnostic Ri > {thermal_options.richardson_threshold:g} criterion while axial natural convection remained disabled there. See richardson_diagnostic in the result summary."
                    )
            if indicator_tracker is not None:
                summary["indicators"] = indicator_tracker.finish(
                    complete=int(last_report_state.time_s) == schedule.duration_s
                )
            if record_wall_history:
                summary["wall_history"] = [
                    key for key in ("inner", "nowTWPE", "nowLR") if key in temperatures
                ]
            if result_sink is not None:
                return result_sink.finish(summary, network)
            return CoupledResults(
                result,
                temperatures,
                indexed(tmv_rows),
                indexed(pump_rows),
                context.q_dics,
                pd.DataFrame(diagnostics).set_index("time_s"),
                summary,
                network,
                pd.DataFrame(stream_rows),
            )
    except BaseException as exc:
        if indicator_tracker is not None:
            try:
                indicator_tracker.finish(complete=False, error=f"{type(exc).__name__}: {exc}")
            except Exception as storage_error:
                if hasattr(exc, "add_note"):
                    exc.add_note(f"Partial indicator export failed: {storage_error}")
        if "hydraulic" in locals() and hasattr(exc, "diagnostics"):
            exc.diagnostics["hydraulic_recovery_order"] = hydraulic.recovery_order
            exc.diagnostics["hydraulic_circulation_reference_reuses"] = (
                hydraulic.circulation_reference_reuses
            )
            exc.diagnostics["hydraulic_recovery_timing"] = dict(
                hydraulic.recovery_timing,
                interpretation="Inclusive wall times; native time overlaps restart time. Do not sum.",
            )
        if result_sink is not None:
            try:
                if "hydraulic" in locals():
                    result_sink.save_events(hydraulic.recovery_events, "native_recovery")
                    result_sink.save_events(hydraulic.reference_events, "pressure_reference")
                    if hasattr(exc, "diagnostics"):
                        exc.diagnostics["hydraulic_recovery_events"] = hydraulic.recovery_events
                        exc.diagnostics["hydraulic_pressure_reference_events"] = (
                            hydraulic.reference_events
                        )
            except Exception as storage_error:
                if hasattr(exc, "add_note"):
                    exc.add_note(f"Partial native-evidence export also failed: {storage_error}")
            try:
                if "flush_reports" in locals():
                    flush_reports()
            except Exception as storage_error:
                if hasattr(exc, "add_note"):
                    exc.add_note(f"Partial report flush also failed: {storage_error}")
            try:
                result_sink.finish(
                    dict(status="INCOMPLETE", error_type=type(exc).__name__, error=str(exc)),
                    locals().get("network", wn),
                    status="FAILED",
                    error=str(exc),
                )
            except Exception as storage_error:
                if hasattr(exc, "add_note"):
                    exc.add_note(f"Partial result finalisation also failed: {storage_error}")
        raise
    finally:
        logger.removeFilter(warning_filter)
