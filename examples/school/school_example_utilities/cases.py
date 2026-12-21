"""School case settings shared by the feasibility and assessment launchers."""

from __future__ import annotations

import csv
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from thapps.results import KPA_PER_METRE

from .. import config as cfg

if TYPE_CHECKING:
    from thapps.coupled import CoupledModel


def parcel_counts(network):
    """Count moving and stationary water parcels in physical pipes and heater sections."""
    parcels = links = 0
    for _, pipe in network.pipes():
        if getattr(pipe, "thermal_kind", None) in {"pipe", "heater"}:
            links += 1
            parcels += len(pipe.packages)
    return {
        "parcels": parcels,
        "links": links,
        "parcels_per_link": parcels / links if links else None,
    }


def format_parcel_counts(counts):
    """Show the current count, denominator and mean for one case."""
    parcels, links = counts["parcels"], counts["links"]
    total = f"{parcels:,} parcel{'s' if parcels != 1 else ''} / {links:,} link{'s' if links != 1 else ''}"
    mean = counts["parcels_per_link"]
    return total if mean is None else f"{total} ({mean:.2f} per link)"


def solver_hashes():
    """Record the Python implementation used by the school workflows."""
    import thapps

    directory = Path(thapps.__file__).resolve().parent
    return {p.name: sha256(p.read_bytes()).hexdigest() for p in sorted(directory.glob("*.py"))}


@dataclass
class SchoolCase:
    """The prepared THAPPS model and the design choices for one school case."""

    name: str
    phase: str
    duration: int
    simulation: CoupledModel
    pressure: dict
    velocity: dict
    domains: dict
    thermal: object
    roles: dict
    reset_outlets: dict
    modes: dict | None = None
    design_flows_L_min: dict = field(default_factory=dict)

    @property
    def inputs(self):
        return self.simulation.inputs

    @property
    def network(self):
        return self.simulation.network

    def run_options(self, folder):
        """Translate the selected school protocol into coupled model options."""
        assessment = self.phase == "assessment"
        metadata = dict(
            scenario=self.phase,
            case=self.name,
            epanet_version="2.2",
            solver_sha256=solver_hashes(),
            fixture_ids=list(self.pressure),
        )
        if assessment:
            metadata["clock_start"] = cfg.ASSESSMENT_START
        if self.name == "S7X":
            metadata["exploratory_comparison"] = {
                "base": "S3",
                "initial_temperatures": "S7X Friday 06:00 bulk after one scheduled weekday",
                "source_seconds": 86400,
                "corrected": True,
                "comparison_reference": "S6X",
                "schedule": "S6X",
                "column": "P_CIRC",
            }
        return dict(
            output_dir=folder,
            label=f"school_{self.phase}",
            metadata=metadata,
            relative_to=cfg.SCHOOL,
            duration_s=self.duration,
            time_step_s=1,
            factor=cfg.AXIAL_CONVECTION_FACTOR,
            chunk_frames=cfg.CHUNK_FRAMES,
            minimum_fixture_pressure_m=self.pressure,
            velocity_limits_m_s=self.velocity,
            tmv_modes=self.modes,
            thermal_options=self.thermal,
            coupling_options=cfg.coupling_options(self.name, assessment, self.inputs.patterns),
            indicator_options=cfg.indicator_options(self.domains, self.reset_outlets, folder)
            if assessment
            else None,
        )


def _overrides(table, case):
    """Start with the same physical settings for the S3 and S7X comparison."""
    base = table.get("S3", {}) if case == "S7X" else {}
    return {**base, **table.get(case, {})}


def resolve_settings(wn, inputs, case):
    """Infer physical paths, then apply editable school design criteria."""
    from thapps.inputs import classify_network
    from thapps.temperature import detect_inclined_runs

    classification = classify_network(
        wn,
        inputs,
        role_overrides=_overrides(cfg.ROLE_OVERRIDES, case),
        domain_overrides=_overrides(cfg.DOMAIN_OVERRIDES, case),
    )
    classification.require_complete()
    overrides = _overrides(cfg.VELOCITY_OVERRIDES_M_S, case)
    limits = {}
    for key, role in sorted(classification.roles.items()):
        if role == "heater":
            continue
        material = inputs.pipes.at[key, "pipe_material"]
        rule = cfg.VELOCITY_CATEGORIES.get((material, role))
        if key not in overrides and rule is None:
            raise ValueError(f"Specify a velocity category for {key} ({material}, {role}).")
        value = overrides[key] if key in overrides else cfg.VELOCITY_LIMITS_M_S[rule]
        if not np.isfinite(value) or value <= 0:
            raise ValueError(f"Invalid velocity limit for {key}.")
        limits[key] = float(value)
    if overrides.keys() - limits.keys():
        raise ValueError(f"Unknown pipe IDs in the velocity overrides for {case}.")
    lengths, descents = detect_inclined_runs(
        wn, inputs, plan_units_per_metre=cfg.MAP_UNITS_PER_METRE
    )
    return classification, limits, lengths, descents


def write_link_report(model, path):
    """Save the resolved inputs for inspection beside the case results."""
    from thapps.temperature import pipe_section_lengths

    run = model.thermal
    inside, outside = pipe_section_lengths(
        model.network,
        model.inputs.pipes,
        demand_nodes=model.inputs.patterns.columns,
        plan_units_per_metre=run.orientation_map_units_per_metre,
    )
    inclines = {
        key: (node, index, run.inclined_run_length_m_by_link[key])
        for node, links in run.buoyancy_entry_zone_runs.items()
        for index, key in enumerate(links, 1)
    }
    with path.open("w", encoding="utf-8", newline="") as stream:
        out = csv.writer(stream)
        out.writerow(
            (
                "ID",
                "domain",
                "role",
                "maximum_velocity_m_s",
                "upper_node",
                "order",
                "inclined_run_length_m",
                "reset_outlet",
                "pipe_length_m",
                "exposed_length_m",
            )
        )
        for key, domain in sorted(model.domains.items()):
            out.writerow(
                (
                    key,
                    domain,
                    model.roles[key],
                    model.velocity.get(key, ""),
                    *inclines.get(key, ("", "", "")),
                    model.reset_outlets.get(key, ""),
                    inside.get(key, ""),
                    outside.get(key, ""),
                )
            )


def prepare_case(case, duration, phase="assessment", snapshot=None):
    """Select the school files and add the per-link and demand-point settings."""
    from thapps.coupled import load_model

    optional = case == "S7X" and phase == "assessment"
    if (not optional and case not in cfg.CASES) or phase not in ("assessment", *cfg.PHASES):
        raise ValueError("Unknown school case or load.")
    if snapshot is not None and phase not in ("max_hot", "max_cold"):
        raise ValueError("Only a design draw can use a circulation snapshot.")
    task = "assessment" if phase == "assessment" else "feasibility"
    root = cfg.SCHOOL / "inputs" / ("s3" if optional else case.lower())
    files = dict(
        settings=Path(cfg.__file__),
        runner=Path(__file__),
        workflow=Path(__file__).resolve().parents[1] / task / "run.py",
    )
    if optional:
        # Reuse only the thermal state of a scheduled weekday. The assessment
        # starts its own Thursday clock, parcel ages, exposures and energy at zero.
        snapshot = root.parent / "s7x" / "S7X_friday_0600_bulk.csv"
        files["schedule_workbook"] = root.parent / "s6x" / "network_properties_assessment.xlsx"
    simulation = load_model(
        root / "network.inp",
        root / f"network_properties_{task}.xlsx",
        root.parent / "physical_properties.xlsx",
        initial_temperatures=snapshot,
        additional_files=files,
    )
    if optional:
        # S3 supplies the design and setpoints. Only the pump command comes from S6X.
        from thapps.inputs import load_network_properties

        source = load_network_properties(files["schedule_workbook"]).patterns
        patterns = simulation.inputs.patterns.copy()
        if (
            "P_CIRC" not in patterns
            or "P_CIRC" not in source
            or not patterns.index.equals(source.index)
        ):
            raise ValueError("S7X requires matching S3 and S6X schedule times and the pump column.")
        patterns["P_CIRC"] = source["P_CIRC"]
        simulation = replace(simulation, inputs=replace(simulation.inputs, patterns=patterns))
    junctions = set(simulation.network.junction_name_list)
    pressure = {}
    for name in simulation.inputs.patterns:
        if name not in junctions:
            continue
        if name[0] not in cfg.MINIMUM_PRESSURE_KPA or not name[1:].isdigit():
            raise ValueError(f"Provide a school pressure category for demand point {name}.")
        pressure[name] = cfg.MINIMUM_PRESSURE_KPA[name[0]] / KPA_PER_METRE
    if not pressure:
        raise ValueError("Include demand points in the Patterns sheet.")
    links, velocity, lengths, descents = resolve_settings(
        simulation.network, simulation.inputs, case
    )
    if phase == "assessment" and cfg.INDICATORS.get("enabled", True):
        # Check the same settings the tracker will receive, without creating output.
        from thapps.indicators import validate_settings

        settings = cfg.indicator_options(links.domains, links.reset_outlets, cfg.SCHOOL)
        validate_settings(settings, links.domains)
    return SchoolCase(
        case,
        phase,
        duration,
        simulation,
        pressure,
        velocity,
        links.domains,
        cfg.thermal_options(case, lengths, descents),
        links.roles,
        links.reset_outlets,
    )
