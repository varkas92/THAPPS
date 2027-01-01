"""Set up EPANET, apply hydraulic controls, solve and recover hydraulic states."""

from __future__ import annotations

import ctypes
import math
import os
import re
import tempfile
from collections import deque
from collections.abc import Mapping
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, replace
from itertools import chain
from math import isfinite
from numbers import Real
from pathlib import Path
from time import perf_counter

import numpy as np
import wntr
from wntr.epanet.exceptions import EpanetException
from wntr.epanet.toolkit import ENepanet
from wntr.epanet.util import EN, FlowUnits

from thapps.inputs import PatternSchedule

# ==========================================================================
# Open-port head losses
# ==========================================================================


def move_fcv_open_losses_to_approach_pipes(network):
    """Return a model copy and audit rows for the converted valves.

    Each row reports the valve and approach pipe internal diameters in
    millimetres as ``valve_internal_diameter_mm`` and ``approach_internal_diameter_mm``.

    The approach junction must have exactly two incident links, no demands or
    emitter, and no native control referencing its head. For a fully open
    valve, moving its resistance preserves the series loss at the same flow.
    The intermediate head changes. An active FCV regulates its flow, so a
    separate upstream resistance can change the attainable operating point.
    This optional conversion leaves zero-K valves untouched. Normal model
    loading preserves the coefficients supplied in the INP.
    """
    result = deepcopy(network)
    rows = []
    for name, valve in result.valves():
        if valve.valve_type != "FCV" or valve.minor_loss == 0:
            continue
        node = result.get_node(valve.start_node_name)
        neighbours = [n for n in result.get_links_for_node(node.name) if n != name]
        if node.node_type != "Junction" or len(neighbours) != 1:
            raise ValueError(
                f"{name}: fixed resistance requires a dedicated two-link approach junction."
            )
        if node.emitter_coefficient or any(d.base_value != 0 for d in node.demand_timeseries_list):
            raise ValueError(f"{name}: approach junction has an external demand or emitter.")
        if any(node in control.requires() for _, control in result.controls()):
            raise ValueError(f"{name}: a native control references the approach junction head.")
        pipe = result.get_link(neighbours[0])
        if pipe.link_type != "Pipe":
            raise ValueError(f"{name}: the adjacent series link must be an ordinary pipe.")
        if not all(math.isfinite(v) and v > 0 for v in (pipe.diameter, valve.diameter)):
            raise ValueError(
                f"{name}: positive finite pipe and valve internal diameters are required."
            )
        k = float(valve.minor_loss)
        if not math.isfinite(k) or k < 0:
            raise ValueError(
                f"{name}: valve minor-loss coefficient must be finite and nonnegative."
            )
        increment = k * (pipe.diameter / valve.diameter) ** 4
        rows.append(
            dict(
                valve_ID=name,
                approach_pipe_ID=pipe.name,
                approach_node_ID=node.name,
                valve_internal_diameter_mm=valve.diameter * 1000,
                approach_internal_diameter_mm=pipe.diameter * 1000,
                original_valve_K=k,
                original_approach_K=float(pipe.minor_loss),
                added_approach_K=increment,
                final_approach_K=float(pipe.minor_loss) + increment,
                final_valve_K=0.0,
            )
        )
        pipe.minor_loss += increment
        valve.minor_loss = 0.0
    return result, rows


def epanet22_open_loss_head_m(flow_m3_s, internal_diameter_m, loss_K):
    """Return the EPANET 2.2 open-valve head loss in metres.

    Use the flow in m³/s, the valve internal diameter in metres and the
    dimensionless minor-loss coefficient.
    """
    # EPANET uses 28.317 L/s per ft³/s. Keep that rounding when
    # checking a reconstructed inlet against the native open-valve loss.
    flow_cfs = flow_m3_s * 1000 / 28.317
    internal_diameter_ft = internal_diameter_m / 0.3048
    return 0.3048 * 0.02517 * loss_K * flow_cfs**2 / internal_diameter_ft**4


# ==========================================================================
# Hydraulic regulation of mixer inlets
# ==========================================================================


class TMVValveControlError(RuntimeError):
    def __init__(self, message, diagnostics):
        self.diagnostics = diagnostics
        super().__init__(message)


def _open_fcv_ids(plan):
    """List the unrestricted inlets, including both ports of a free-flow probe."""
    for ports in plan.values():
        if isinstance(ports, str):
            yield ports
        else:
            yield from ports


class SingleRegulatedTMVs:
    def __init__(self, wn, supplies):
        self.wn = wn
        self.pairs = {name: ("VH_" + name, "VC_" + name) for name in supplies}
        self.pumps = {}
        self.order = []
        visiting = set()
        adjacency = {n: set() for n in wn.node_name_list}
        for _, pipe in wn.pipes():
            adjacency[pipe.start_node_name].add(pipe.end_node_name)
            adjacency[pipe.end_node_name].add(pipe.start_node_name)

        def descendants(name):
            if name in self.pumps:
                return self.pumps[name]
            if name in visiting:
                raise ValueError("TMV supplies must be acyclic.")
            visiting.add(name)
            pumps = set()
            for child in supplies[name]:
                if child in wn.pump_name_list:
                    pumps.add(child)
                elif child in supplies:
                    pumps.update(descendants(child))
                elif child not in wn.junction_name_list:
                    raise ValueError(f"{name}: unknown supplied demand {child}.")
            visiting.remove(name)
            self.pumps[name] = pumps
            self.order.append(name)
            return pumps

        for name, pair in self.pairs.items():
            if any(n not in wn.valve_name_list or wn.get_link(n).valve_type != "FCV" for n in pair):
                raise ValueError(f"{name}: two named FCV inlets are required.")
            # Thermal mixing stubs may separate valve ends from the mixer node.
            reached, pending = set(), [wn.get_link(pair[0]).end_node_name]
            while pending:
                node = pending.pop()
                if node not in reached:
                    reached.add(node)
                    pending.extend(adjacency[node] - reached)
            if name not in reached or wn.get_link(pair[1]).end_node_name not in reached:
                raise ValueError(f"{name}: both FCVs must discharge to one passive mixing region.")
            descendants(name)
        self.cached = {}
        self.statistics = dict(
            checked_calls=0,
            candidate_solves=0,
            free_flow_probes=0,
            selection_corrections=0,
            warning5_retries=0,
            warning5_recoveries=0,
            warning5_examples=[],
            unresolved_calls=0,
            examples=[],
        )

    def initial(self, settings, requests):
        plan = {}
        protected = []
        for name, pair in self.pairs.items():
            if any(requests.get(p, 0.0) > 0 for p in self.pumps[name]):
                protected.append(name)
                continue
            positive = [p for p in pair if settings[p] > 0]
            if len(positive) == 1:
                plan[name] = positive[0]
            elif len(positive) == 2:
                plan[name] = self.cached.get(name, tuple(pair))
        return plan, protected

    def resolve_probe(self, plan, settings, state):
        """Resolve one mixer child-first from its unrestricted inlet flows."""
        updated = dict(plan)
        for name in self.order:
            if not isinstance(plan.get(name), tuple):
                continue
            pair = self.pairs[name]
            excess = [state.link_flow_m3_s[p] - settings[p] for p in pair]
            regulated = pair[0] if excess[0] >= excess[1] else pair[1]
            updated[name] = pair[1] if regulated == pair[0] else pair[0]
            return updated
        return updated

    def reprobe(self, plan, settings, state, seen, *, issues=(), warned_fcvs=()):
        """Switch only when EPANET stopped regulating the selected inlet.

        No custom head or flow tolerance can trigger a valve change. `issues`
        is retained for call compatibility, but has no control authority.
        """
        for name in self.order:
            pair = self.pairs[name]
            if name not in plan or not all(settings[p] > 0 for p in pair):
                continue
            opened = plan[name]
            if isinstance(opened, tuple):
                continue
            regulated = pair[1] if opened == pair[0] else pair[0]
            if warned_fcvs and regulated not in warned_fcvs:
                continue
            if state.link_status.get(regulated) not in {"OPEN", "CLOSED"}:
                continue
            updated = dict(plan, **{name: regulated})
            if tuple(sorted(updated.items())) not in seen:
                return updated
        return dict(plan)


def rejected_port_details(state, wn, settings, issues):
    """Preserve the actual head/flow discrepancy, not just its error label."""
    names = {issue.split(":", 1)[0] for issue in issues} & settings.keys()
    result = {}
    for name in sorted(names):
        valve = wn.get_link(name)
        achieved = state.link_flow_m3_s[name]
        minimum = epanet22_open_loss_head_m(achieved, valve.diameter, valve.minor_loss)
        result[name] = dict(
            requested_m3_s=settings[name],
            achieved_m3_s=achieved,
            upstream_head_m=state.node_head_m[valve.start_node_name],
            downstream_head_m=state.node_head_m[valve.end_node_name],
            minimum_loss_at_achieved_flow_m=minimum,
            status=state.link_status.get(name),
            minor_loss_K=valve.minor_loss,
        )
    return result


# ==========================================================================
# Network preparation and hydraulic time stepping
# ==========================================================================

RECOVERABLE_NATIVE_CODES = frozenset({1, 110})
SEED_WARNING_CODES = frozenset({5, 6})  # valve delivery, negative pressure


def setup_network(inp_file, time_step: int, duration: int):
    """Load an INP and set simulation times without generating demand or TMV controls.

    WNTR reads network values into SI. Existing patterns, demand categories,
    valve settings, controls and the headloss formula are preserved.
    Chemical/water-quality simulation is disabled.
    """
    if isinstance(time_step, bool) or int(time_step) != time_step or time_step <= 0:
        raise ValueError("time_step must be a positive integer number of seconds.")
    if isinstance(duration, bool) or int(duration) != duration or duration < 0:
        raise ValueError("duration must be a nonnegative integer number of seconds.")

    wn = wntr.network.WaterNetworkModel(str(inp_file))
    wn.options.quality.parameter = "NONE"
    wn.options.time.hydraulic_timestep = int(time_step)
    # The native pattern interval and offset belong to the INP.
    wn.options.time.report_timestep = int(time_step)
    wn.options.time.duration = int(duration)
    return wn


def run_hydraulic_simulation(wn):
    """Run EPANET 2.2 with the supplied network's own controls and patterns.

    This helper does not implement an automatic TMV controller. The network's
    existing settings and controls are used as supplied.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        simulator = wntr.sim.EpanetSimulator(wn)
        return simulator.run_sim(
            file_prefix=str(Path(tmpdir) / "hydraulics"),
            version=2.2,
            convergence_error=True,
        )


@dataclass(frozen=True)
class HydraulicState:
    """One solved state, using SI flows and metres of head/pressure head.

    EPANET 2.2's live EN_STATUS getter distinguishes closed from conducting;
    link_open must not be presented as the full OPEN/ACTIVE valve status.
    """

    time_s: float
    fixture_requests_m3_s: dict[str, float]
    pump_requests_m3_s: dict[str, float]
    node_demand_m3_s: dict[str, float]
    node_head_m: dict[str, float]
    node_pressure_m: dict[str, float]
    link_flow_m3_s: dict[str, float]
    link_velocity_m_s: dict[str, float]
    link_open: dict[str, bool]
    fcv_setting_m3_s: dict[str, float]
    warnings: tuple[str, ...]
    link_status: dict[str, str]
    status_detail_source: str
    pressure_reference: dict | None = None
    tmv_fcv_control: dict | None = None
    native_warning_code: int = 0
    native_warning_fcvs: tuple[str, ...] = ()


class HydraulicConvergenceError(RuntimeError):
    """Native failure with diagnostics retained before temporary files close."""

    def __init__(self, time_s, native_code, diagnostics, report_text, inp_text):
        self.time_s, self.native_code = time_s, native_code
        self.diagnostics = diagnostics
        self.report_text, self.inp_text = report_text, inp_text
        if diagnostics.get("unresolved_mixer_recovery"):
            super().__init__(
                f"Unresolved mixer hydraulics at {time_s} s (EPANET warning {native_code}). "
                "No acceptable recovery. The interval was not advanced."
            )
            return
        if diagnostics.get("nonfinite_fields"):
            super().__init__(
                f"Non-finite EPANET output at {time_s} s (native code {native_code}, "
                f"fields: {', '.join(diagnostics['nonfinite_fields'])})."
            )
            return
        super().__init__(
            f"EPANET did not obtain a stable hydraulic solution at {time_s} s "
            f"(native code {native_code}; iterations={diagnostics.get('iterations')}; "
            f"relative error={diagnostics.get('relative_error')})."
        )


class HydraulicStepper:
    """An EPANET 2.2 project kept open between hydraulic solves.

    Use as a context manager. At each current time call solve(), then advance().
    The returned interval belongs to the just-solved state. The coupled
    model uses the delivered flows for water transport and heat exchange
    and supplies the inlet settings for the next solve.

    A working copy replaces junction demands with workbook requests. Each fixture
    has a base demand of 1 L/s and a one-value pattern updated before every solve.
    A positive workbook pump request starts the pump at its INP base speed.
    EPANET determines the delivered flow. Native source and unmanaged pump
    patterns keep their own timing. Original inputs remain unchanged.
    """

    def __init__(
        self,
        wn,
        schedule: PatternSchedule,
        *,
        detailed_status=False,
        numerical_length_scale=1.0,
        boundary_links=(),
        zero_fcv_mode="active",
        failure_recovery="none",
        max_restarts=3,
        max_restarts_per_step=None,
        recovery_note=None,
        isolated_reference="none",
        recovery_order="restart_first",
        reuse_circulation_reference=None,
        stationary_zero_flow=False,
    ):
        if not isinstance(schedule, PatternSchedule):
            raise TypeError("schedule must be returned by sample_patterns().")
        if wn.options.hydraulic.headloss != "D-W":
            raise ValueError(
                "HydraulicStepper requires D-W with absolute roughness in metres. "
                "H-W coefficients cannot be reinterpreted as absolute roughness."
            )
        self.schedule = schedule
        if zero_fcv_mode not in {"active", "closed"}:
            raise ValueError("zero_fcv_mode must be active or closed.")
        self.zero_fcv_mode = zero_fcv_mode
        if failure_recovery not in {"none", "cold_restart_once"}:
            raise ValueError("failure_recovery must be none or cold_restart_once.")
        if isinstance(max_restarts, bool) or not isinstance(max_restarts, int) or max_restarts < 1:
            raise ValueError("max_restarts must be a positive integer.")
        budget = max_restarts if max_restarts_per_step is None else max_restarts_per_step
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
            raise ValueError("max_restarts_per_step must be a positive integer.")
        self.failure_recovery = failure_recovery
        # max_restarts is retained as a direct-API alias. There is no run-wide
        # retry limit: all controller trials at one physical time share this
        # small allowance, and advancing physical time replenishes it.
        self.max_restarts = budget
        self.max_restarts_per_step = budget
        self._restart_budget_time_s = None
        self._restarts_at_time = 0
        self._seed_attempt_time_s = None
        self._seed_trials = {}
        self.maximum_restarts_at_one_time = 0
        self.recovery_note = recovery_note
        self.recovery_events = []
        if recovery_order not in {"restart_first", "reference_first"}:
            raise ValueError("recovery_order must be restart_first or reference_first.")
        self.recovery_order = recovery_order
        self.recovery_timing = dict(
            native_attempt_wall_s=0.0,
            fresh_restart_wall_s=0.0,
            reference_wall_s=0.0,
            native_attempts=0,
            fresh_restart_attempts=0,
            reference_attempts=0,
            forward_seed_attempts=0,
            forward_seed_wall_s=0.0,
        )
        if isolated_reference not in {"none", "zero_demand", "source_equilibrium"}:
            raise ValueError("isolated_reference must be none, zero_demand or source_equilibrium.")
        if isolated_reference != "none" and zero_fcv_mode != "closed":
            raise ValueError("Isolated reference requires explicit zero-FCV closure.")
        if reuse_circulation_reference is not None and not isinstance(
            reuse_circulation_reference, bool
        ):
            raise ValueError("reuse_circulation_reference must be Boolean or None (automatic).")
        compatible_recovery = (
            isolated_reference == "source_equilibrium"
            and recovery_order == "restart_first"
            and failure_recovery != "none"
        )
        if reuse_circulation_reference is True and not compatible_recovery:
            raise ValueError(
                "Circulation reference reuse requires source_equilibrium, restart_first and native recovery."
            )
        self.isolated_reference = isolated_reference
        requested_reuse = (
            compatible_recovery
            if reuse_circulation_reference is None
            else reuse_circulation_reference
        )
        # Emitters can withdraw water even if every prescribed demand is zero.
        self.reuse_circulation_reference = requested_reuse and not any(
            node.emitter_coefficient for _, node in wn.junctions()
        )
        self._circulation_reference_signature = None
        self.circulation_reference_reuses = 0
        self.reference_events = []
        self.reference_solve_count = 0
        self.reference_component_solve_count = 0
        self.maximum_reference_exchange_m3_s = 0.0
        self._reference_session = None
        self._native_time_origin_s = 0
        if not np.isfinite(numerical_length_scale) or numerical_length_scale < 1:
            raise ValueError("numerical_length_scale must be finite and at least one.")
        self.length_scale = float(numerical_length_scale)
        self.flow_scale = self.length_scale**2.5
        self.wn = deepcopy(wn)
        self._boundaries = {}
        for name in boundary_links:
            link = self.wn.get_link(name)
            source, physical = link.start_node_name, link.end_node_name
            if (
                link.link_type != "Pipe"
                or source not in self.wn.reservoir_name_list
                or physical not in self.wn.junction_name_list
                or len(self.wn.get_links_for_node(source)) != 1
                or physical in schedule.flows.columns
                or self.wn.get_node(physical).emitter_coefficient
                or link.check_valve
            ):
                raise ValueError(
                    f"{name}: a virtual boundary must connect a dedicated reservoir to a demand-free junction."
                )
            if physical in {end for _, end in self._boundaries.values()}:
                raise ValueError("Two virtual sources cannot share one physical boundary junction.")
            for _, control in self.wn.controls():
                if self.wn.get_node(physical) in control.requires() or link in control.requires():
                    raise ValueError(
                        "Native controls cannot reference a contracted virtual source connector."
                    )
            self._boundaries[name] = (source, physical)
        self.fixture_ids = tuple(
            n for n in schedule.flows.columns if n in self.wn.junction_name_list
        )
        self.pump_ids = tuple(n for n in schedule.flows.columns if n in self.wn.pump_name_list)
        unknown = set(schedule.flows.columns) - set(self.fixture_ids) - set(self.pump_ids)
        if unknown:
            raise ValueError(f"Flow columns are neither junctions nor pumps: {sorted(unknown)}.")
        self.time_s = 0
        self.finished = False
        self._solved = False
        self._api = None
        self._temp = None
        self._hyd_open = False
        self._entered = False
        self.detailed_status = bool(detailed_status)
        self._native_status = {}
        self._last_converged_state = None
        self._native_halt_error = None
        self._tmv_fcv_control = None
        self._tmv_open_ports = {}
        self._inlet_retry_time_s = None
        self._discarded_native_trial = False
        self._forward_seed_eligible = (
            (
                not wn.tank_name_list
                and not list(wn.controls())
                and not any(node.head_timeseries.pattern_name for _, node in wn.reservoirs())
                and not any(pump.speed_pattern_name for _, pump in wn.pumps())
                and not any(node.emitter_coefficient for _, node in wn.junctions())
            )
            if failure_recovery != "none"
            else False
        )
        self._prepare_working_copy()
        if self.failure_recovery != "none" or self.isolated_reference != "none":
            if self.wn.tank_name_list or list(self.wn.controls()):
                raise ValueError(
                    "Cold restart requires no free-surface tanks or native controls/rules."
                )
            if any(node.head_timeseries.pattern_name for _, node in self.wn.reservoirs()):
                raise ValueError(
                    "Cold restart requires constant source heads, without source patterns."
                )
            if any(pump.speed_pattern_name for _, pump in self.wn.pumps()):
                raise ValueError("Cold restart requires pumps without native speed patterns.")

        self._stationary_idle = False
        self._stationary_static = _idle_state(self) if stationary_zero_flow else None

    def _prepare_working_copy(self):
        hydraulic = self.wn.options.hydraulic
        hydraulic.inpfile_units = "LPS"
        hydraulic.inpfile_pressure_units = "METERS"
        hydraulic.demand_model = "DDA"
        hydraulic.demand_multiplier = 1
        hydraulic.pattern = None
        self.wn.options.quality.parameter = "NONE"
        times = self.wn.options.time
        times.duration = self.schedule.duration_s
        times.hydraulic_timestep = self.schedule.time_step_s
        # Workbook demands use a one-value pattern updated at every solve.
        # Native source heads and unmanaged pump speeds keep the INP clock.
        self._native_pattern_clock = any(
            r.head_timeseries.pattern_name for _, r in self.wn.reservoirs()
        ) or any(
            p.speed_pattern_name for n, p in self.wn.pumps() if n not in self.pump_ids
        )
        if not self._native_pattern_clock:
            times.pattern_timestep = self.schedule.time_step_s
            times.pattern_start = 0
        times.report_timestep = self.schedule.time_step_s
        times.report_start = 0
        for _, node in self.wn.junctions():
            node.demand_timeseries_list.clear()
            node.add_demand(0, None)
        for position, name in enumerate(self.fixture_ids):
            pattern_name = f"THAPPS_FLOW_{position}"
            while pattern_name in self.wn.pattern_name_list:
                pattern_name += "_"
            self.wn.add_pattern(pattern_name, [0])
            node = self.wn.get_node(name)
            node.demand_timeseries_list[0].base_value = 0.001  # 1 L/s in SI.
            node.demand_timeseries_list[0].pattern_name = pattern_name
        self._pump_speeds = {}
        for name in self.pump_ids:
            pump = self.wn.get_link(name)
            self._pump_speeds[name] = float(pump.base_speed)
            pump.speed_pattern_name = None

    def __enter__(self):
        if self._entered:
            raise RuntimeError("Create a new HydraulicStepper for each run.")
        self._entered = True
        self._temp = tempfile.TemporaryDirectory(prefix="thapps_hyd_")
        try:
            self._open_native_project()
        except BaseException:
            try:
                self.close()
            except Exception:
                pass
            raise
        return self

    def _open_native_project(self):
        # Closed project files can be reused; failure evidence has already
        # been copied into the recovery event before a restart. An unlimited
        # simulation duration must not accumulate one native working folder
        # per recovery in the temporary directory.
        folder = Path(self._temp.name) / "native_project"
        folder.mkdir(parents=True, exist_ok=True)
        exported = self._export_network()
        if self._native_time_origin_s:
            # Native HTIME is read-only. A new project starts at native 0;
            # external time and pattern sampling remain absolute. This is
            # valid only for the explicitly guarded quasi-static networks.
            if exported is self.wn:
                exported = deepcopy(exported)
            exported.options.time.duration = self.schedule.duration_s - self._native_time_origin_s
        wntr.network.write_inpfile(exported, str(folder / "network.inp"), units="LPS")
        self._api = ENepanet(version=2.2)
        self._api.ENopen(
            str(folder / "network.inp"),
            str(folder / "network.rpt"),
            str(folder / "network.bin"),
        )
        if self._api.ENgetflowunits() != int(FlowUnits.LPS):
            raise RuntimeError("The working EPANET project must use LPS.")
        aliases = {end: start for start, end in self._boundaries.values()}
        self._node_indices = {
            name: self._api.ENgetnodeindex(aliases.get(name, name))
            for name in self.wn.node_name_list
        }
        self._link_indices = {
            name: self._api.ENgetlinkindex(name)
            for name in self.wn.link_name_list
            if name not in self._boundaries
        }
        self._pattern_indices = {
            name: int(self._api.ENgetnodevalue(self._node_indices[name], EN.PATTERN))
            for name in self.fixture_ids
        }
        self._api.ENopenH()
        self._hyd_open = True
        self._api.ENinitH(10)  # Initialise flows; do not save a hydraulic file.
        self._discarded_native_trial = False
        self._native_halt_error = None
        self._native_status = {}
        if self.detailed_status:
            self._native_call("EN_setstatusreport", ctypes.c_int(2))
            for name, link in self.wn.links():
                status = str(link.initial_status).upper()
                self._native_status[name] = (
                    status if status in {"OPEN", "CLOSED", "ACTIVE"} else "CONDUCTING"
                )

    def _export_network(self):
        """Static D-W similarity transform; the public working network stays SI.

        L,H,D,roughness -> s; Q -> s**2.5; viscosity -> s**1.5.
        Relative roughness, Reynolds number and every physical head-loss equation
        are preserved. Fixed internal EPANET status tolerances become finer when
        results are transformed back. No free-surface tank dynamics are scaled.
        """
        if self.length_scale == 1 and not self._boundaries:
            return self.wn
        if self.wn.tank_name_list:
            raise ValueError("Hydraulic numerical rescaling does not support free-surface tanks.")
        # Unscaled, dimensioned pressure/rule controls require a separate mapping.
        for _, control in self.wn.controls():
            condition = control._condition
            if not isinstance(
                condition,
                (
                    wntr.network.controls.SimTimeCondition,
                    wntr.network.controls.TimeOfDayCondition,
                ),
            ):
                raise ValueError("Rescaled hydraulics currently supports time controls only.")
            for action in control.actions():
                if action.target()[1] != "status":
                    raise ValueError("Rescaled native controls must change link status only.")
        result = deepcopy(self.wn)
        # An explicitly nonphysical source connector has exactly zero head loss.
        # Contract it in the private solve rather than approximating it with an
        # enormous-diameter, tiny-length pipe (an ill-conditioned conductance).
        # The original nodes/link remain in public outputs and thermal metadata.
        for name, (source, physical) in self._boundaries.items():
            result.remove_link(name)
            for neighbour in list(result.get_links_for_node(physical)):
                link = result.get_link(neighbour)
                if link.start_node_name == physical:
                    link.start_node = result.get_node(source)
                if link.end_node_name == physical:
                    link.end_node = result.get_node(source)
            result.remove_node(physical)
        length, flow = self.length_scale, self.flow_scale
        for _, node in result.nodes():
            if node.node_type == "Reservoir":
                node.base_head *= length
            else:
                node.elevation *= length
                for demand in node.demand_timeseries_list:
                    demand.base_value *= flow
                if node.emitter_coefficient:
                    node.emitter_coefficient *= (
                        flow / length**result.options.hydraulic.emitter_exponent
                    )
        for _, link in result.links():
            if link.link_type == "Pipe":
                link.length *= length
                link.diameter *= length
                link.roughness *= length
            elif link.link_type == "Valve":
                link.diameter *= length
                if link.valve_type == "FCV":
                    link.initial_setting *= flow
                elif link.valve_type in {"PRV", "PSV", "PBV"}:
                    link.initial_setting *= length
            elif link.link_type == "Pump" and link.pump_type == "POWER":
                link.power *= flow * length
        for _, curve in result.curves():
            if curve.curve_type in {"HEAD", "HEADLOSS"}:
                curve.points = [(q * flow, h * length) for q, h in curve.points]
            elif curve.curve_type == "EFFICIENCY":
                curve.points = [(q * flow, efficiency) for q, efficiency in curve.points]
        hydraulic = result.options.hydraulic
        hydraulic.viscosity *= length**1.5
        hydraulic.minimum_pressure *= length
        hydraulic.required_pressure *= length
        hydraulic.headerror *= length
        hydraulic.flowchange *= flow
        return result

    def _require_open(self):
        if not self._hyd_open:
            raise RuntimeError("Use HydraulicStepper inside a with block.")
        if self.finished:
            raise RuntimeError("The hydraulic schedule is finished.")

    def _set_pattern_value(self, index, value):
        # Public EPANET 2.2 C function not wrapped by WNTR 1.3.2's ENepanet.
        # Keep the call on WNTR's project and use its normal error handler.
        self._api.errcode = self._api.ENlib.EN_setpatternvalue(
            self._api._project,
            ctypes.c_int(index),
            ctypes.c_int(1),
            ctypes.c_double(value),
        )
        self._api._error()

    def _native_call(self, name, *args):
        self._api.errcode = getattr(self._api.ENlib, name)(self._api._project, *args)
        self._api._error()

    def _read_native_status(self, link_open, warning_code):
        if not self.detailed_status:
            return {
                name: "CONDUCTING" if opened else "CLOSED" for name, opened in link_open.items()
            }, ()
        # Public EN_copyreport flushes/reopens the native report. Clear it after
        # reading so a long run does not copy an ever-growing file at each step.
        target = Path(self._temp.name) / "current_status.rpt"
        self._native_call("EN_copyreport", ctypes.c_char_p(os.fsencode(target)))
        report = target.read_text(errors="replace")
        warned_fcvs = (
            tuple(re.findall(r"WARNING:\s+FCV\s+(\S+)\s+open but cannot deliver flow", report))
            if warning_code == 5 else ()
        )
        for line in report.splitlines():
            match = re.search(r"\b(?:FCV|PRV|PSV|PBV|TCV|GPV|Pump|Pipe|CV)\s+(\S+)\s+(.+)", line)
            if not match or match.group(1) not in self._native_status:
                continue
            name, status = match.groups()
            if "switched from " in status or "changed from " in status:
                status = status.rsplit(" to ", 1)[-1]
            if status.startswith("active"):
                self._native_status[name] = "ACTIVE"
            elif status.startswith("open"):
                self._native_status[name] = "OPEN"
            elif status.startswith(("closed", "temporarily closed")):
                self._native_status[name] = "CLOSED"
        self._native_call("EN_clearreport")
        return {
            name: self._native_status[name] if opened else "CLOSED"
            for name, opened in link_open.items()
        }, warned_fcvs

    def _capture_hydraulic_failure(
        self, settings, requests, warning_start, native_code, *,
        native_exception=None, nonfinite_fields=None,
    ):
        """Retain native diagnostics while the failed EPANET project is open."""
        diagnostics = dict(
            time_s=self.time_s,
            native_time_origin_s=self._native_time_origin_s,
            native_code=int(native_code),
            requested_fcv_flows_m3_s=settings,
            open_fcvs=sorted(_open_fcv_ids(self._tmv_open_ports)),
            fixture_requests_m3_s={n: float(requests[n]) for n in self.fixture_ids},
            pump_requests_m3_s={n: float(requests[n]) for n in self.pump_ids},
            numerical_length_scale=self.length_scale,
            numerical_flow_scale=self.flow_scale,
            zero_fcv_mode=self.zero_fcv_mode,
            boundary_links=list(self._boundaries),
            restart_budget_scope="physical_hydraulic_time",
            max_restarts_per_step=self.max_restarts_per_step,
            restart_attempts_at_current_time=(
                self._restarts_at_time if self._restart_budget_time_s == self.time_s else 0
            ),
            total_fresh_restarts=len(self.recovery_events),
            warnings=list(self._api.errcodelist[warning_start:]),
        )
        if nonfinite_fields:
            diagnostics["nonfinite_fields"] = nonfinite_fields
        if native_exception is not None:
            diagnostics["native_exception"] = str(native_exception)
        if self._last_converged_state is not None:
            diagnostics["last_converged_state"] = asdict(self._last_converged_state)
        # These are failed-iteration observations, never accepted physical results.
        observed = {}
        for name, index in self._link_indices.items():
            try:
                q = self._api.ENgetlinkvalue(index, EN.FLOW) / (1000 * self.flow_scale)
                observed[name] = dict(
                    conducting=bool(self._api.ENgetlinkvalue(index, EN.STATUS)),
                    flow_m3_s=q if np.isfinite(q) else None,
                )
            except Exception:
                continue
        for name, (source, physical) in self._boundaries.items():
            adjacent = [n for n in self.wn.get_links_for_node(physical) if n != name]
            q = (
                None
                if any(n not in observed or observed[n]["flow_m3_s"] is None for n in adjacent)
                else sum(
                    observed[n]["flow_m3_s"]
                    * (1 if self.wn.get_link(n).start_node_name == physical else -1)
                    for n in adjacent
                )
            )
            observed[name] = dict(conducting=True, flow_m3_s=q)
        diagnostics["failed_iteration_links_not_a_solution"] = observed
        heads = {}
        for name, index in self._node_indices.items():
            try:
                value = self._api.ENgetnodevalue(index, EN.HEAD) / self.length_scale
                if np.isfinite(value):
                    heads[name] = value
            except Exception:
                continue
        diagnostics["failed_iteration_heads_m_not_a_solution"] = heads
        diagnostics["pressure_reference_note"] = (
            "Closed links and active FCVs can separate the pressure equations. "
            "Use the report and replay; failed-iteration values do not prove feasibility."
        )
        for label, code in (("iterations", 0), ("relative_error", 1)):
            value = ctypes.c_double()
            try:
                status = self._api.ENlib.EN_getstatistic(
                    self._api._project, ctypes.c_int(code), ctypes.byref(value)
                )
                if status == 0 and np.isfinite(value.value):
                    diagnostics[label] = value.value
            except Exception as exc:
                diagnostics[f"{label}_capture_error"] = str(exc)
        folder = Path(self._temp.name) / "native_project"
        report, inp = folder / "failure.rpt", folder / "failure.inp"
        report_text, inp_text = "", ""
        # Capture independently: a report-copy failure must not prevent the INP
        # capture. Both are attempted before temporary-project cleanup.
        try:
            self._native_call("EN_copyreport", ctypes.c_char_p(os.fsencode(report)))
            report_text = report.read_text(errors="replace")
        except Exception as exc:
            diagnostics["report_capture_error"] = str(exc)
        try:
            self._api.ENsaveinpfile(str(inp))
            inp_text = inp.read_text(errors="replace")
        except Exception as exc:
            diagnostics["inp_capture_error"] = str(exc)
        return HydraulicConvergenceError(
            self.time_s, int(native_code), diagnostics, report_text, inp_text
        )

    def _apply_requests(self, settings, requests):
        for name in self.fixture_ids:
            self._set_pattern_value(self._pattern_indices[name], float(requests[name]) * 1000)
        for name in self.pump_ids:
            index = self._link_indices[name]
            if requests[name] == 0:
                self._api.ENsetlinkvalue(index, EN.STATUS, 0)
                self._native_status[name] = "CLOSED"
            else:
                speed = self._pump_speeds[name]
                if not isfinite(speed) or speed <= 0:
                    raise ValueError(f"Pump {name}: a finite positive running speed is required.")
                # A positive setting starts the pump. A subsequent OPEN would
                # reset its speed to 1.0 in the EPANET 2.2 toolkit.
                self._api.ENsetlinkvalue(index, EN.SETTING, speed)
                self._native_status[name] = "OPEN"
        for name, flow in settings.items():
            self._api.ENsetlinkvalue(
                self._link_indices[name], EN.SETTING, flow * 1000 * self.flow_scale
            )
            if flow == 0 and self.zero_fcv_mode == "closed":
                self._api.ENsetlinkvalue(self._link_indices[name], EN.STATUS, 0)
                self._native_status[name] = "CLOSED"
            else:
                self._native_status[name] = "ACTIVE"
        for name in _open_fcv_ids(self._tmv_open_ports):
            self._api.ENsetlinkvalue(self._link_indices[name], EN.STATUS, 1)
            self._native_status[name] = "OPEN"

    def configure_single_regulated_tmvs(self, supplies):
        """Opt-in paired control using the validated workbook hierarchy."""
        if self.zero_fcv_mode != "closed":
            raise ValueError("Single-regulated TMVs require explicit zero-port closure.")
        self._tmv_fcv_control = SingleRegulatedTMVs(self.wn, supplies)
        # Native OPEN/ACTIVE decisions, not a post-solve head/flow threshold,
        # determine whether the selected regulating inlet needs to change.
        if not self.detailed_status:
            self.detailed_status = True
            self._native_call("EN_setstatusreport", ctypes.c_int(2))
            self._native_status = {
                name: str(link.initial_status).upper() for name, link in self.wn.links()
            }

    def _run_native_once(self, settings, requests):
        start = perf_counter()
        self.recovery_timing["native_attempts"] += 1
        try:
            return self._run_native_once_impl(settings, requests)
        finally:
            self.recovery_timing["native_attempt_wall_s"] += perf_counter() - start

    def _run_native_once_impl(self, settings, requests):
        warning_start = len(self._api.errcodelist)
        try:
            solved_time = self._api.ENrunH()
        except EpanetException as exc:
            native_code = self._api.errcode
            if native_code != 110:
                raise
            raise self._capture_hydraulic_failure(
                settings, requests, warning_start, native_code, native_exception=exc
            ) from exc
        expected = self.time_s - self._native_time_origin_s
        if solved_time != expected:
            raise RuntimeError(
                f"Hydraulic clock mismatch: absolute {self.time_s}, native expected {expected}, got {solved_time}."
            )
        if self._api.errcode in (1, 2):
            error = self._capture_hydraulic_failure(
                settings, requests, warning_start, self._api.errcode
            )
            if (
                error.native_code == 1
                and str(self.wn.options.hydraulic.unbalanced).upper() == "STOP"
            ):
                # A successful ENrunH with a different valve plan does not
                # clear this native project's halt flag. ENnextH would then
                # return zero before the physical schedule ends.
                self._native_halt_error = error
            raise error
        return warning_start

    def _restart_budget_available(self):
        if self._restart_budget_time_s != self.time_s:
            self._restart_budget_time_s = self.time_s
            self._restarts_at_time = 0
            self._seed_trials.clear()
        return self._restarts_at_time < self.max_restarts_per_step

    def _mark_restart_budget_exhausted(self, error):
        error.diagnostics.update(
            cold_restart_budget_exhausted=self.max_restarts_per_step,
            cold_restart_budget_scope="physical_hydraulic_time",
            cold_restart_budget_time_s=self.time_s,
            cold_restart_attempts_at_time=self._restarts_at_time,
            total_fresh_restarts=len(self.recovery_events),
        )

    def _restart_native(self, error, settings, requests):
        if not self._restart_budget_available():
            self._mark_restart_budget_exhausted(error)
            raise error
        self._restarts_at_time += 1
        self.maximum_restarts_at_one_time = max(
            self.maximum_restarts_at_one_time, self._restarts_at_time
        )
        start = perf_counter()
        self.recovery_timing["fresh_restart_attempts"] += 1
        try:
            return self._restart_native_impl(error, settings, requests)
        finally:
            self.recovery_timing["fresh_restart_wall_s"] += perf_counter() - start

    def _restart_native_impl(self, error, settings, requests):
        event = dict(
            time_s=self.time_s,
            outcome="ATTEMPTING",
            native_code=error.native_code,
            restart_at_current_time=self._restarts_at_time,
            max_restarts_per_step=self.max_restarts_per_step,
            previous_native_time_origin_s=self._native_time_origin_s,
            original_failure=dict(
                diagnostics=error.diagnostics,
                report_text=error.report_text,
                inp_text=error.inp_text,
            ),
        )
        self.recovery_events.append(event)
        if self.recovery_note:
            trigger = (
                "non-finite hydraulic output"
                if error.diagnostics.get("nonfinite_fields")
                else "unbalanced native solve (warning 1)"
                if error.native_code == 1
                else f"Error {error.native_code}"
            )
            self.recovery_note(
                f"HYDRAULICS: {trigger} at t={self.time_s} s; fresh native project, "
                f"same requests; restart {self._restarts_at_time}/{self.max_restarts_per_step} "
                f"at this physical time; run total={len(self.recovery_events)}."
            )
        self._close_native_project()
        self._native_time_origin_s = self.time_s
        try:
            self._open_native_project()
            self._apply_requests(settings, requests)
            warning_start = self._run_native_once(settings, requests)
            state = self._read_native_state(settings, requests, warning_start)
        except Exception as retry_error:
            event["outcome"] = "FAILED"
            if isinstance(retry_error, HydraulicConvergenceError):
                retry_error.diagnostics["failure_before_cold_restart"] = event["original_failure"]
                retry_error.diagnostics["cold_restart_attempts"] = len(self.recovery_events)
            raise
        event["outcome"] = "NATIVE_CONVERGED_PENDING_PHYSICAL_CHECKS"
        if self.recovery_note:
            self.recovery_note(
                f"HYDRAULICS: fresh solve converged at t={self.time_s} s; "
                "extra flow, pressure and balance checks are diagnostic only."
            )
        return state

    def _solve_reference_state(self, settings, requests):
        start = perf_counter()
        self.recovery_timing["reference_attempts"] += 1
        try:
            return self._solve_reference_state_impl(settings, requests)
        finally:
            self.recovery_timing["reference_wall_s"] += perf_counter() - start

    def _solve_reference_state_impl(self, settings, requests):
        values = self._reference_session.solve(
            self.wn,
            settings,
            {n: float(requests[n]) for n in self.fixture_ids},
            {n: float(requests[n]) for n in self.pump_ids},
            self._last_converged_state,
            Path(self._temp.name) / "isolated_work",
            time_s=self.time_s,
            scale=self.length_scale,
            open_ports=self._tmv_open_ports,
        )
        for name in self._boundaries:
            values["link_velocity_m_s"][name] = 0.0
            values["link_status"][name] = "BOUNDARY"
        state = HydraulicState(
            time_s=self.time_s,
            fixture_requests_m3_s={n: float(requests[n]) for n in self.fixture_ids},
            pump_requests_m3_s={n: float(requests[n]) for n in self.pump_ids},
            warnings=tuple(values["pressure_reference"].get("external_native_warnings", ())),
            native_warning_code=values["pressure_reference"].get("external_native_code", 0),
            status_detail_source=(
                "validated_source_equilibrium_active_set"
                if self.isolated_reference == "source_equilibrium"
                else "validated_isolated_active_set"
            ),
            **values,
        )
        self.reference_solve_count += 1
        self.reference_component_solve_count += state.pressure_reference.get(
            "component_native_solves", 1
        )
        self.maximum_reference_exchange_m3_s = max(
            self.maximum_reference_exchange_m3_s, state.pressure_reference["maximum_exchange_m3_s"]
        )
        self._solved = True
        self._last_converged_state = state
        return state

    def _stationary_requests_zero(self, settings, pump_overrides):
        state = self._stationary_static
        if state is None or not isinstance(settings, Mapping):
            return False
        if (
            set(settings) != set(state.fcv_setting_m3_s)
            or not _all_zero(settings.values())
            or set(pump_overrides or {}) - {self.pump_ids[0]}
        ):
            return False
        # Check effective requests, including the current controller's
        # pump override, not a future workbook event or a flow tolerance.
        pos = self.schedule.flows.index.searchsorted(self.time_s, side="right") - 1
        requests = dict(self.schedule.flows.iloc[pos])
        requests.update(pump_overrides or {})
        return set(requests) == set(state.fixture_requests_m3_s) | {self.pump_ids[0]} and _all_zero(
            requests.values()
        )

    def _stationary_step(self, settings, pump_requests_m3_s):
        """Use hydrostatic heads during a guarded idle period. Reopen EPANET on exit."""
        self._require_open()
        if self._stationary_requests_zero(settings, pump_requests_m3_s):
            if not self._stationary_idle:
                self._stationary_idle = True
                self._circulation_reference_signature = None
                self._tmv_open_ports = {}  # Drop the previous flowing valve plan.
                if self._reference_session is not None:
                    # The old pumped reference must never cross pump-off.
                    self._reference_session = None
                self.reference_events.append(
                    dict(
                        time_s=self.time_s,
                        event="ENTER_STATIC_ZERO_FLOW",
                        native_solve=False,
                        flow_basis="exact zero withdrawals, pump request and FCV settings",
                        head_basis="single source head; reference gauge for isolated stagnant sections",
                    )
                )
                if self.recovery_note:
                    self.recovery_note(
                        f"HYDRAULICS: t={self.time_s} s; exact static zero-flow state. "
                        "EPANET idle; thermal stepping continues."
                    )
            self._solved = True
            # Leave _last_converged_state as the last native/pumped
            # reference result. The thermal controller sees this zero
            # state through its ordinary previous_hydraulics input.
            return replace(self._stationary_static, time_s=self.time_s)
        if self._stationary_idle:
            self._close_native_project()
            self._native_time_origin_s = self.time_s
            self._open_native_project()
            self._stationary_idle = False
            self.reference_events.append(
                dict(
                    time_s=self.time_s,
                    event="EXIT_STATIC_ZERO_FLOW",
                    reason="a nonzero request or a guard no longer holds",
                )
            )
            if self.recovery_note:
                self.recovery_note(f"HYDRAULICS: t={self.time_s} s; resuming full EPANET solve.")
        return None

    def solve_checked(self, settings, *, pump_requests_m3_s=None, feasibility=None):
        """Solve the requested hydraulic state, including a guarded idle state if enabled."""
        if self._stationary_static is not None:
            stationary = self._stationary_step(settings, pump_requests_m3_s)
            if stationary is not None:
                return stationary
        previous = self._last_converged_state
        if self._tmv_fcv_control is not None:
            state = self._solve_single_regulated(settings, pump_requests_m3_s, feasibility)
        else:
            state = self._solve_checked_legacy(
                settings, pump_requests_m3_s=pump_requests_m3_s, feasibility=feasibility
            )
        if state.native_warning_code in SEED_WARNING_CODES:
            requests = {**state.fixture_requests_m3_s, **state.pump_requests_m3_s}
            guarded = self._guard_mixer_recovery(settings, state)
            recovered = self._try_forward_seed(
                settings, requests, warned_state=state, feasibility=feasibility
            )
            if recovered is None and guarded:
                # The native project may now contain a discarded inlet trial.
                # Keep that diagnostic separate from the last trusted state.
                self._last_converged_state = previous
                self._solved = False
                self._discarded_native_trial = True
                self._tmv_fcv_control.statistics["unresolved_calls"] += 1
                error = self._capture_hydraulic_failure(
                    settings, requests, len(self._api.errcodelist), state.native_warning_code
                )
                error.diagnostics.update(
                    unresolved_mixer_recovery=True, warnings=list(state.warnings),
                    rejected_state=asdict(state),
                    recovery_attempts=[e for e in self.recovery_events if e["time_s"] == self.time_s],
                )
                raise HydraulicConvergenceError(
                    self.time_s, state.native_warning_code, error.diagnostics,
                    error.report_text, error.inp_text,
                )
            if recovered is not None:
                if state.tmv_fcv_control is not None:
                    metadata = dict(
                        state.tmv_fcv_control,
                        open_ports=dict(self._tmv_open_ports),
                        native_warnings=list(recovered.warnings),
                        native_forward_seed_recovery=True,
                    )
                    recovered = replace(recovered, tmv_fcv_control=metadata)
                self._last_converged_state = state = recovered
        if state.tmv_fcv_control is not None and self._tmv_fcv_control is not None:
            self._tmv_fcv_control.cached.update(self._tmv_open_ports)
        return state

    def _guard_mixer_recovery(self, settings, state):
        """Restrict the fail-closed behaviour to enabled, active mixer recovery."""
        return (
            self.failure_recovery != "none"
            and self._tmv_fcv_control is not None
            and any(q > 0 for q in state.fixture_requests_m3_s.values())
            and any(
                settings.get(port, 0) > 0
                for pair in self._tmv_fcv_control.pairs.values() for port in pair
            )
        )

    def _recovery_issues(self, state, settings, feasibility):
        """Validate a recovery candidate only. Ordinary solves keep their normal policy."""
        if feasibility is None:
            # Direct stepper calls have no user-specified pressure requirements.
            # Import lazily because coupled imports this module.
            from .coupled import CouplingOptions, _feasibility
            issues = _feasibility(state, self.wn, {}, CouplingOptions(), settings)[0]
        else:
            issues = feasibility(state, settings)[0]
        reverse = [
            f"{name}: reverse mixer flow" for name, requested in settings.items()
            if requested > 0 and state.link_flow_m3_s[name] < 0
        ]
        return [*issues, *reverse]

    def _retry_warning5_inlet(self, state, settings, pump_requests, plan, seen, feasibility=None):
        """Try one previously visited regulating side from a new native state.

        This is one additional valve choice per hydraulic time. Its EPANET
        solve shares the existing restart budget with all the other choices.
        """
        if (
            state.native_warning_code != 5
            or self._inlet_retry_time_s == self.time_s
            or self._reference_session is not None
        ):
            return state, plan, None
        control = self._tmv_fcv_control
        alternate = control.reprobe(
            plan, settings, state, seen=(), warned_fcvs=state.native_warning_fcvs
        )
        if alternate == plan or tuple(sorted(alternate.items())) not in seen:
            return state, plan, None
        # A failed optional trial may halt the live project. We must be able
        # to resume at the same time without losing tank or control history.
        if not self._can_discard_trial(settings, state):
            return state, plan, None

        mixer = next(n for n in plan if plan[n] != alternate[n])
        event = dict(
            time_s=self.time_s, mixer=mixer, original_code=5,
            original_warnings=list(state.warnings),
            original_regulating_inlet=alternate[mixer],
            retry_regulating_inlet=plan[mixer],
        )
        self._inlet_retry_time_s = self.time_s
        control.statistics["warning5_retries"] += 1
        control.statistics["candidate_solves"] += 1
        self._tmv_open_ports = alternate
        try:
            trial = self.solve(settings, pump_requests_m3_s=pump_requests)
            event.update(retry_code=trial.native_warning_code, retry_warnings=list(trial.warnings))
        except HydraulicConvergenceError as exc:
            trial = None
            event.update(retry_code=exc.native_code, reason=str(exc))
        accepted = trial is not None and not trial.warnings and trial.native_warning_code == 0
        if accepted and self._guard_mixer_recovery(settings, state):
            event["retry_issues"] = self._recovery_issues(trial, settings, feasibility)
            accepted = not event["retry_issues"]
        event["recovered"] = accepted
        if accepted:
            control.statistics["warning5_recoveries"] += 1
            state, plan = trial, alternate
        if len(control.statistics["warning5_examples"]) < 10:
            control.statistics["warning5_examples"].append(event)
        if self.recovery_note:
            outcome = "recovered" if accepted else "original warning retained"
            self.recovery_note(
                f"TMV FCV: t={self.time_s} s; EPANET warning 5 at {mixer}; "
                f"retried regulation at {event['retry_regulating_inlet']}; {outcome}."
            )
        return state, plan, event

    def _can_discard_trial(self, settings, state):
        return (
            not self.wn.tank_name_list
            and not self.wn.num_controls
            and not self._native_pattern_clock
            and set(settings) == set(state.fcv_setting_m3_s)
        )

    def _solve_single_regulated(self, settings, pump_requests, feasibility):
        control = self._tmv_fcv_control
        position = np.searchsorted(self.schedule.flows.index, self.time_s, side="right") - 1
        requests = dict(self.schedule.flows.iloc[position])
        requests.update(pump_requests or {})
        plan, protected = control.initial(settings, requests)
        seen, attempts = set(), []
        original = self._last_converged_state
        control.statistics["checked_calls"] += 1
        error = None
        regulated = None
        # Each pass changes only valve operation, never requests or physical time.
        for _ in range(4 * len(plan) + 4):
            signature = tuple(sorted(plan.items()))
            if signature in seen:
                break
            seen.add(signature)
            self._tmv_open_ports = plan
            control.statistics["candidate_solves"] += 1
            try:
                state = self._solve_checked_legacy(
                    settings, pump_requests_m3_s=pump_requests, feasibility=feasibility
                )
                if self._tmv_open_ports != plan:
                    # A native retry may already have resolved a free-flow probe.
                    plan = dict(self._tmv_open_ports)
                    seen.add(tuple(sorted(plan.items())))
                issues = feasibility(state, settings)[0] if feasibility is not None else ()
                probing = any(isinstance(p, tuple) for p in plan.values())
                control.statistics["free_flow_probes"] += int(probing)
                attempts.append(
                    dict(
                        open_ports=dict(plan), issues=list(issues),
                        rejected_ports=rejected_port_details(state, self.wn, settings, issues),
                    )
                )
                if probing:
                    # Both inlets were deliberately released to learn which to
                    # regulate. Such a trial must never reach thermal transport.
                    updated = control.resolve_probe(plan, settings, state)
                    if tuple(sorted(updated.items())) in seen:
                        name = next(n for n in control.order if isinstance(plan.get(n), tuple))
                        hot, cold = control.pairs[name]
                        updated[name] = cold if updated[name] == hot else hot
                else:
                    regulated = (state, plan)
                    error = None
                    updated = control.reprobe(plan, settings, state, seen)
            except HydraulicConvergenceError as exc:
                error = exc
                attempts.append(dict(open_ports=dict(plan), native_code=exc.native_code))
                # No unrestricted-flow decision is made from a failed iterate.
                updated = {
                    n: tuple(control.pairs[n])
                    if all(settings[p] > 0 for p in control.pairs[n])
                    else p
                    for n, p in plan.items()
                }
            self._last_converged_state = original
            if updated == plan:
                break
            plan = updated

        if regulated is None:
            control.statistics["unresolved_calls"] += 1
            self._solved = False
            if error is not None:
                error.diagnostics["single_regulated_tmv_attempts"] = attempts
                raise error
            raise TMVValveControlError(
                "The inlet search ended before a regulating choice was solved.",
                dict(single_regulated_tmv_attempts=attempts),
            )

        state, plan = regulated
        unfinished = self._tmv_open_ports != plan
        state, plan, retry = self._retry_warning5_inlet(
            state, settings, pump_requests, plan, seen, feasibility
        )
        if unfinished and not (retry and retry["recovered"]):
            control.statistics["unresolved_calls"] += 1
            if error is not None and (
                state.native_warning_code != 5 or not self._can_discard_trial(settings, state)
            ):
                self._solved = False
                error.diagnostics["single_regulated_tmv_attempts"] = attempts
                raise error
        if self._tmv_open_ports != plan:
            # Only a fully commanded, balanced solution can reach transport.
            # The discarded trial may have halted the project, so start fresh
            # on the next solve unless the existing fallback succeeds first.
            self._discarded_native_trial = True
            self._reference_session = None
            self._circulation_reference_signature = None
        self._tmv_open_ports = plan
        self._solved = True
        # Commit the inlet choice only after the final warning recovery.
        metadata = dict(
            mode="single_regulated",
            open_ports=dict(plan),
            pump_flow_protected_tmvs=protected,
            candidate_solves=len(attempts) + int(retry is not None),
            hydraulic_acceptance="epanet",
            native_warnings=list(state.warnings),
        )
        if retry is not None:
            metadata["warning5_retry"] = retry
        state = replace(state, tmv_fcv_control=metadata)
        self._last_converged_state = state
        count = metadata["candidate_solves"]
        if count > 1:
            control.statistics["selection_corrections"] += count - 1
            if len(control.statistics["examples"]) < 10:
                control.statistics["examples"].append(dict(time_s=self.time_s, **metadata))
                if self.recovery_note:
                    self.recovery_note(
                        f"TMV FCV: t={self.time_s} s; selected regulating inlets; "
                        f"{count} hydraulic candidates evaluated."
                    )
        return state

    def _solve_checked_legacy(self, settings, *, pump_requests_m3_s=None, feasibility=None):
        """Use EPANET's returned result without an independent acceptance gate.

        The callback remains accepted for API compatibility. Custom diagnostic
        tolerances never generate native-code-zero failures, fresh restarts or
        virtual-reference attempts. solve() handles native warnings/errors.
        """
        return self.solve(settings, pump_requests_m3_s=pump_requests_m3_s)

    def _resume_full_network(self, reason):
        self.reference_events.append(
            dict(time_s=self.time_s, event="EXIT_ISOLATED_REFERENCE", reason=reason)
        )
        if self.recovery_note:
            self.recovery_note(
                f"HYDRAULICS: t={self.time_s} s; leaving isolated reference ({reason}); "
                "fresh full-network solve at the same physical time."
            )
        self._reference_session = None
        self._circulation_reference_signature = None
        self._close_native_project()
        self._native_time_origin_s = self.time_s
        self._open_native_project()

    def _zero_draw_circulation_signature(self, settings, requests):
        """Fixed pump commands and the active valve topology for zero draw."""
        if (
            not self.reuse_circulation_reference
            or any(requests[n] != 0 for n in self.fixture_ids)
            or not any(requests[n] > 0 for n in self.pump_ids)
        ):
            return None
        # The reference solver receives the current magnitudes on every call;
        # only a zero/nonzero transition changes the proposed valve topology.
        return (
            tuple(float(requests[n]) for n in self.pump_ids),
            tuple(sorted(n for n, flow in settings.items() if flow > 0)),
            tuple(sorted(self._tmv_open_ports.items())),
        )

    def _forward_seed_routes(self, settings, requests, error, warned_state):
        """Rank checked supply routes from topology and native status evidence."""
        targets = {n for n in self.fixture_ids if requests[n] > 0}
        targets.update(self.wn.get_link(n).start_node_name for n, q in settings.items() if q > 0)
        incoming = {}
        for name, link in self.wn.links():
            a, b = link.start_node_name, link.end_node_name
            if link.link_type == "Pump" and name in self.pump_ids and requests[name] == 0:
                continue
            if (
                link.link_type == "Valve"
                and self.zero_fcv_mode == "closed"
                and settings.get(name) == 0
            ):
                continue
            if link.link_type == "Pipe" and str(link.initial_status).upper() == "CLOSED":
                continue
            incoming.setdefault(b, []).append(a)
            if link.link_type == "Pipe" and not link.check_valve:
                incoming.setdefault(a, []).append(b)
        distance = dict.fromkeys(targets, 0)
        queue = deque(targets)
        while queue:
            b = queue.popleft()
            for a in incoming.get(b, ()):
                if a not in distance:
                    distance[a] = distance[b] + 1
                    queue.append(a)
        observations = (
            error.diagnostics.get("failed_iteration_links_not_a_solution", {}) if error else {}
        )
        switched = (
            set(re.findall(r"\bCV\s+(\S+)\s+(?:switched|changed) from ", error.report_text))
            if error
            else set()
        )
        fixtures = set(self.fixture_ids)
        contracted = {node for _, node in self._boundaries.values()}
        junctions = set(self.wn.junction_name_list)
        candidates = []
        for name, pipe in self.wn.pipes():
            node = pipe.end_node_name
            if (
                not pipe.check_valve
                or node not in distance
                or node not in junctions
                or node in fixtures
                or node in contracted
                or self.wn.get_node(node).emitter_coefficient
            ):
                continue
            if error:
                evidence = observations.get(name, {})
                suspect = (
                    name in switched
                    or evidence.get("conducting") is False
                    or (evidence.get("flow_m3_s") is not None and evidence["flow_m3_s"] <= 0)
                )
            else:
                suspect = not warned_state.link_open[name] or warned_state.link_flow_m3_s[name] <= 0
            candidates.append((not suspect, -pipe.diameter, distance[node], name, node))
        # Parallel check valves can feed the same junction. Applying the same
        # draw there a second time would repeat the same native problem.
        routes = {}
        for *_, link, node in sorted(candidates):
            routes.setdefault(node, (link, node))
        return list(routes.values())

    def _alternate_seed_plans(self, plan, settings, state, evidence):
        """One change per plan, prioritising the mixer implicated by the warning."""
        control = self._tmv_fcv_control
        retry = (state.tmv_fcv_control or {}).get("warning5_retry") or {}
        warned = set(state.native_warning_fcvs)
        trial_fcvs = set(evidence.get("seed_warned_fcvs", ())) | set(
            evidence.get("target_warned_fcvs", ())
        )
        candidates = []
        for index, name in enumerate(control.order):
            # Pump-protected mixers are absent from the active plan. A closed
            # port or a two-port diagnostic probe is never an alternative.
            hot, cold = control.pairs[name]
            if plan.get(name) not in (hot, cold) or min(settings[hot], settings[cold]) <= 0:
                continue
            opposite = cold if plan[name] == hot else hot
            miss = max(abs(state.link_flow_m3_s[p] - settings[p]) for p in (hot, cold))
            priority = (
                opposite not in trial_fcvs, name != retry.get("mixer"),
                opposite not in warned, -miss, index,
            )
            candidates.append((priority, name, opposite))
        for _, name, opposite in sorted(candidates):
            yield {**plan, name: opposite}

    def _try_forward_seed(self, settings, requests, *, error=None, warned_state=None,
                          feasibility=None):
        """Keep the first native attempt. Expand only a final unresolved mixer warning.

        An unstable native solve favours a different junction. If a restored
        target solves with warnings or fails its checks, vary the inlet first.
        All trials consume the existing per-time budget, including cold restarts.
        """
        guarded = warned_state is not None and self._guard_mixer_recovery(settings, warned_state)
        if (
            not self._forward_seed_eligible
            or (self._seed_attempt_time_s == self.time_s and not guarded)
            or self._reference_session is not None
            or not any(q > 0 for q in settings.values())
            or not self._restart_budget_available()
        ):
            return None
        draw = 0.5 * max((requests[n] for n in self.fixture_ids), default=0.0)
        if draw <= 0:
            return None
        routes = self._forward_seed_routes(settings, requests, error, warned_state)
        if not routes:
            return None
        plan = dict(self._tmv_open_ports)
        commands = (tuple(sorted(settings.items())), tuple(sorted(requests.items())))

        def attempt(route, ports):
            key = (commands, route[1], tuple(sorted(ports.items())))
            if key in self._seed_trials:
                return None, self._seed_trials[key]
            self._seed_attempt_time_s = self.time_s
            result = self._run_forward_seed(
                settings, requests, route, ports, draw, error, warned_state,
                guarded=guarded, feasibility=feasibility,
            )
            event = self.recovery_events[-1]
            self._seed_trials[key] = event
            return result, event

        found, first = attempt(routes[0], plan)
        if found is not None or not guarded or not self._restart_budget_available():
            return found

        variants = self._alternate_seed_plans(plan, settings, warned_state, first)
        alternate = next(variants, None)
        # If the temporary draw itself lost regulation, change that inlet
        # and prefer a different junction. If only the restored target
        # warned, keep the useful junction and switch the inlet there.
        change_both = bool(first.get("seed_warned_fcvs"))
        if alternate and (change_both or first.get("target_solved")):
            preferred = routes[1] if change_both and len(routes) > 1 else routes[0]
            found, _ = attempt(preferred, alternate)
            if found is not None:
                return found

        # Otherwise favour another junction with unchanged regulation.
        # Each alternative flips only one active inlet pair. The shared
        # per-time budget limits the search even for large networks.
        for ports in chain((plan, alternate), variants):
            if ports is None:
                continue
            for route in routes:
                if not self._restart_budget_available():
                    return None
                found, _ = attempt(route, ports)
                if found is not None:
                    return found
        return None

    def _run_forward_seed(self, settings, requests, route, plan, draw, error, warned_state,
                          *, guarded, feasibility):
        """Solve a temporary project, clearing the extra draw before the real solve."""
        cv, node = route
        self._restarts_at_time += 1
        self.maximum_restarts_at_one_time = max(
            self.maximum_restarts_at_one_time, self._restarts_at_time
        )
        self.recovery_timing["forward_seed_attempts"] += 1
        code = error.native_code if error else warned_state.native_warning_code
        original = (
            dict(
                diagnostics=error.diagnostics,
                report_text=error.report_text,
                inp_text=error.inp_text,
            )
            if error
            else dict(
                diagnostics=dict(
                    native_code=code, warnings=list(warned_state.warnings), time_s=self.time_s
                )
            )
        )
        event = dict(
            time_s=self.time_s,
            native_code=code,
            strategy="native_forward_seed",
            outcome="FORWARD_SEED_REJECTED",
            restart_at_current_time=self._restarts_at_time,
            max_restarts_per_step=self.max_restarts_per_step,
            seed_link=cv,
            seed_junction=node,
            requested_open_ports=dict(plan),
            seed_draw_Lmin=draw * 60000,
            original_failure=original,
        )
        self.recovery_events.append(event)
        fields = (
            "_temp",
            "_api",
            "_hyd_open",
            "_native_time_origin_s",
            "_node_indices",
            "_link_indices",
            "_pattern_indices",
            "_native_status",
            "_native_halt_error",
            "_solved",
            "_last_converged_state",
        )
        trial = copy(self)
        trial._temp = trial._api = None
        trial._hyd_open = trial._solved = False
        trial._native_time_origin_s = self.time_s
        trial._last_converged_state = None
        picked_plan = dict(plan)
        control = self._tmv_fcv_control
        if control:
            for name, value in picked_plan.items():
                cached = control.cached.get(name)
                if isinstance(value, tuple) and isinstance(cached, str):
                    picked_plan[name] = cached
        seed_plan = dict(picked_plan)
        if control:
            # Relax only the first mixed downstream-controlled mixer in
            # supply-first order, leaving pump-protected pairs untouched.
            for name in reversed(control.order):
                if name in seed_plan and all(settings.get(p, 0) > 0 for p in control.pairs[name]):
                    seed_plan[name] = control.pairs[name]
                    break
        began = perf_counter()
        try:
            trial._temp = tempfile.TemporaryDirectory(prefix="thapps_hyd_seed_")
            trial._open_native_project()
            index = trial._node_indices[node]
            if trial._api.ENgetnodevalue(index, EN.BASEDEMAND) != 0:
                event["reason"] = "seed junction does not have a zero base demand"
                return None
            trial._tmv_open_ports = seed_plan
            trial._apply_requests(settings, requests)
            trial._api.ENsetnodevalue(index, EN.BASEDEMAND, draw * 1000 * trial.flow_scale)
            try:
                start = trial._run_native_once(settings, requests)
                seed = trial._read_native_state(settings, requests, start)
            finally:
                trial._api.ENsetnodevalue(index, EN.BASEDEMAND, 0.0)
            event["seed_warnings"] = list(seed.warnings)
            event["seed_warned_fcvs"] = list(seed.native_warning_fcvs)
            event["seed_through_cv_Lmin"] = seed.link_flow_m3_s[cv] * 60000
            if control:
                # A terminal warned solve can be left with a free-flow probe.
                # Resolve those probe settings with the existing TMV policy.
                for _ in range(len(picked_plan)):
                    if not any(isinstance(v, tuple) for v in picked_plan.values()):
                        break
                    picked_plan = control.resolve_probe(picked_plan, settings, seed)
            trial._tmv_open_ports = picked_plan
            event["target_open_ports"] = dict(picked_plan)
            trial._last_converged_state = None
            trial._apply_requests(settings, requests)
            start = trial._run_native_once(settings, requests)
            state = trial._read_native_state(settings, requests, start)
            event["target_solved"] = True
            event["target_code"] = state.native_warning_code
            event["target_warned_fcvs"] = list(state.native_warning_fcvs)
            event["restored_demand_m3_s"] = state.node_demand_m3_s[node]
            if state.native_warning_code or state.warnings or state.node_demand_m3_s[node] != 0.0:
                event["target_warnings"] = list(state.warnings)
                event["reason"] = "native target warned or temporary demand was not cleared"
                return None
            if guarded:
                issues = self._recovery_issues(state, settings, feasibility)
                event["target_issues"] = issues
                if issues:
                    event["reason"] = "restored hydraulic state failed physical checks"
                    return None
            # Adopt the solved native project so its clock/state can advance
            # normally. The failed or warned original was kept intact until now.
            self.close()
            for field in fields:
                setattr(self, field, getattr(trial, field))
            trial._api = trial._temp = None
            trial._hyd_open = False
            self._tmv_open_ports = picked_plan
            self._discarded_native_trial = False
            event["outcome"] = "FORWARD_SEED_CONVERGED"
            if self.recovery_note:
                self.recovery_note(
                    f"HYDRAULICS: native forward seed via {cv} at t={self.time_s} s; "
                    "original requests converged after clearing the temporary draw."
                )
            return state
        except (HydraulicConvergenceError, EpanetException) as rejected:
            event["reason"] = str(rejected)
            event["seed_retry_native_code"] = getattr(rejected, "native_code", None)
            return None
        finally:
            trial.close()
            self.recovery_timing["forward_seed_wall_s"] += perf_counter() - began

    def _try_isolated_reference(self, error, settings, requests):
        if self.isolated_reference == "none" or (
            self.isolated_reference != "source_equilibrium"
            and any(requests[n] != 0 for n in self.fixture_ids)
        ):
            return None
        # A pump outside the command list has no known effective request.
        # Preserve the original failure if a static recovery cannot represent it.
        if any(name not in requests for name in self.wn.pump_name_list):
            error.diagnostics["isolated_reference_rejected"] = dict(
                reason="Pressure recovery requires a command for each pump."
            )
            return None
        # A failed native CV status is a proposal, never an accepted topology.
        # If the original proposal cannot be solved, test one additional active
        # set in which OPEN CVs carrying non-forward failed flow are zero-flow
        # boundaries. All existing equivalence checks still apply afterwards.
        proposed_closed = []
        observations = error.diagnostics.get("failed_iteration_links_not_a_solution", {})
        for name, pipe in self.wn.pipes():
            observed = observations.get(name, {})
            flow = observed.get("flow_m3_s")
            if (
                pipe.check_valve
                and observed.get("conducting")
                and flow is not None
                and np.isfinite(flow)
                and flow <= 0
            ):
                proposed_closed.append(name)
        candidates = [("failed_native_status", error.diagnostics, [])]
        seen_closures = {()}

        def add_candidate(hypothesis, closed):
            closed = sorted(set(closed))
            key = tuple(closed)
            if key in seen_closures:
                return
            seen_closures.add(key)
            alternate = dict(error.diagnostics)
            alternate["failed_iteration_links_not_a_solution"] = deepcopy(observations)
            for name in closed:
                alternate["failed_iteration_links_not_a_solution"][name]["conducting"] = False
            candidates.append((hypothesis, alternate, closed))

        if proposed_closed:
            add_candidate("nonforward_check_valves", proposed_closed)
        # In pure circulation, a source inlet bounding a zero-withdrawal loop
        # must have zero net exchange. A failed iterate can leak a small
        # POSITIVE flow through that CV as well as a negative one. Its sign
        # cannot establish the active set. Test individual source-boundary CV
        # hypotheses only when the structural detector finds an eligible
        # zero-withdrawal pumped component; all original-equation checks below
        # still decide acceptance. Never alter a successful native solve.
        if self.isolated_reference == "source_equilibrium" and not any(
            requests[n] != 0 for n in self.fixture_ids
        ):
            for name, pipe in self.wn.pipes():
                observed = observations.get(name, {})
                if (
                    not pipe.check_valve
                    or not observed.get("conducting")
                    or name in proposed_closed
                ):
                    continue
                alternate = dict(error.diagnostics)
                alternate["failed_iteration_links_not_a_solution"] = deepcopy(observations)
                closures = proposed_closed + [name]
                for closed in closures:
                    alternate["failed_iteration_links_not_a_solution"][closed]["conducting"] = False
                try:
                    eligible = detect_isolated_plans(
                        self.wn,
                        alternate,
                        active_hypothesis={n for n, q in settings.items() if q > 0},
                        source_equilibrium=True,
                    )
                except ValueError:
                    eligible = []
                if eligible:
                    add_candidate("zero_exchange_boundary:" + name, closures)
            # Multiple source inlets may all appear OPEN in a failed iterate.
            # A single-CV trial cannot isolate that loop. Propose the complete
            # source cutset, irrespective of failed flow signs; validation is
            # exactly the same as for every other reference candidate.
            cutset = propose_zero_exchange_cv_cutset(
                self.wn,
                error.diagnostics,
                settings,
                {n: requests[n] for n in self.wn.pump_name_list},
            )
            if cutset:
                add_candidate("zero_exchange_cv_cutset", cutset)
        rejections = []
        for hypothesis, diagnostics, candidate_closed in candidates:
            self._reference_session = IsolatedReferenceSession(
                diagnostics, reference_mode=self.isolated_reference
            )
            if hypothesis != "failed_native_status" and self.recovery_note:
                self.recovery_note(
                    f"HYDRAULICS: t={self.time_s} s; testing zero-flow boundary hypothesis "
                    f"{hypothesis}; original-equation checks still required."
                )
            try:
                state = self._solve_reference_state(settings, requests)
            except Exception as exc:
                self._reference_session = None
                rejections.append(
                    dict(hypothesis=hypothesis, error_type=type(exc).__name__, reason=str(exc))
                )
                continue
            if hypothesis != "failed_native_status":
                state.pressure_reference["failed_native_cv_hypothesis"] = dict(
                    candidate_closed_cvs=candidate_closed,
                    hypothesis=hypothesis,
                    accepted_only_after_equivalence_checks=True,
                    original_topology_rejections=rejections,
                )
            break
        else:
            error.diagnostics["isolated_reference_rejected"] = dict(
                rejections[-1], attempts=rejections
            )
            if self.recovery_note:
                reason = rejections[-1]
                self.recovery_note(
                    f"HYDRAULICS: t={self.time_s} s; pressure-reference recovery unavailable "
                    f"({reason['error_type']}: {reason['reason']}); diagnostics retained."
                )
            return None
        reference = state.pressure_reference
        if (
            reference.get("mode") == "source_equilibrium_zero_demand"
            and reference.get("source_equilibrium_validated") is True
        ):
            self._circulation_reference_signature = self._zero_draw_circulation_signature(
                settings, requests
            )
        self.reference_events.append(
            dict(
                time_s=self.time_s,
                event="ENTER_ISOLATED_REFERENCE",
                original_failure=dict(
                    diagnostics=error.diagnostics,
                    report_text=error.report_text,
                    inp_text=error.inp_text,
                ),
                reference=reference,
                eligible_for_circulation_reuse=self._circulation_reference_signature is not None,
            )
        )
        if self.recovery_note:
            if self.isolated_reference == "source_equilibrium":
                locations = ", ".join(
                    f"{c['anchor']} at {c['head_m']:.6f} m"
                    for c in state.pressure_reference["components"]
                )
                self.recovery_note(
                    f"HYDRAULICS: t={self.time_s} s; source-equilibrium recovery; "
                    f"reference {locations}; extra reference exchange <= "
                    f"{state.pressure_reference['maximum_exchange_m3_s'] * 60000:.6g} L/min."
                )
            else:
                self.recovery_note(
                    f"HYDRAULICS: t={self.time_s} s; isolated zero-demand circuit solved; "
                    f"reference exchange <= {state.pressure_reference['maximum_exchange_m3_s'] * 60000:.6g} L/min. "
                    "Absolute isolated pressures are assumed."
                )
        return state

    def solve(
        self,
        fcv_settings_m3_s: dict[str, float] | None = None,
        *,
        pump_requests_m3_s: dict[str, float] | None = None,
    ) -> HydraulicState:
        """Apply current requests and optional FCV flow settings, then solve once.

        Setting an FCV restores regulating operation. The default active mode
        also regulates zero requests. In the optional closed mode, exactly-zero
        requests instead receive an explicit CLOSED status; a later positive
        setting restores regulation. Returned flow is always the achieved flow.
        Warnings remain visible for feasibility checks.

        Optional pump requests override this solve's pattern requests, allowing
        the coupled controller to close/reopen the pump from current demand.
        They neither set pump speed nor force achieved flow, and do not mutate
        the original schedule. Non-finite output is reported before it can
        enter the mixer or transport calculation. A configured cold restart
        can retry those exact requests at the same simulation time.
        """
        self._require_open()
        self._restart_budget_available()
        settings = {}
        for name, value in ({} if fcv_settings_m3_s is None else fcv_settings_m3_s).items():
            if name not in self.wn.valve_name_list or self.wn.get_link(name).valve_type != "FCV":
                raise ValueError(f"{name!r} is not an FCV in this network.")
            if isinstance(value, (bool, np.bool_)):
                raise ValueError(f"FCV {name}: a finite nonnegative SI flow is required.")
            try:
                value = float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"FCV {name}: a finite nonnegative SI flow is required.") from exc
            if not np.isfinite(value) or value < 0:
                raise ValueError(f"FCV {name}: a finite nonnegative SI flow is required.")
            settings[name] = value
        if (self.failure_recovery != "none" or self.isolated_reference != "none") and set(
            settings
        ) != {n for n, valve in self.wn.valves() if valve.valve_type == "FCV"}:
            raise ValueError(
                "Cold restart requires explicit settings for every FCV on every solve."
            )
        position = np.searchsorted(self.schedule.flows.index, self.time_s, side="right") - 1
        requests = self.schedule.flows.iloc[position].copy()
        for name, value in (pump_requests_m3_s or {}).items():
            if name not in self.pump_ids:
                raise ValueError(f"{name}: pump override must reference a pump pattern.")
            if isinstance(value, (bool, np.bool_)):
                raise ValueError("Pump requests must be finite nonnegative SI flows.")
            value = float(value)
            if not np.isfinite(value) or value < 0:
                raise ValueError("Pump requests must be finite nonnegative SI flows.")
            requests[name] = value
        if self._reference_session is not None:
            if self.recovery_order == "restart_first" and self.failure_recovery != "none":
                signature = self._circulation_reference_signature
                if signature is None:
                    self._resume_full_network(
                        "restart-first policy returns to the original network for this solve"
                    )
                elif signature != self._zero_draw_circulation_signature(settings, requests):
                    self._resume_full_network(
                        "circulation demand, pump command or valve mode changed"
                    )
                else:
                    try:
                        # Reuse the validated recovery path. Solve and recheck
                        # the reduced model for this step; never return old results.
                        state = self._solve_reference_state(settings, requests)
                    except Exception as exc:
                        self._resume_full_network(
                            f"circulation reuse rejected: {type(exc).__name__}: {exc}"
                        )
                    else:
                        self.circulation_reference_reuses += 1
                        state.pressure_reference["circulation_reused_session"] = True
                        return state
            else:
                try:
                    return self._solve_reference_state(settings, requests)
                except Exception as exc:
                    self._resume_full_network(f"{type(exc).__name__}: {exc}")
        if self._discarded_native_trial:
            self._close_native_project()
            self._native_time_origin_s = self.time_s
            self._open_native_project()
        halted = self._native_halt_error
        if halted is not None and self.failure_recovery == "none":
            raise halted
        if halted is None:
            self._apply_requests(settings, requests)
        try:
            if halted is None:
                warning_start = self._run_native_once(settings, requests)
                return self._read_native_state(settings, requests, warning_start)
            else:
                # The previous attempt (possibly a fresh retry) halted this
                # project. Start the next candidate at the same physical time,
                # under the existing shared restart budget.
                return self._restart_native(halted, settings, requests)
        except HydraulicConvergenceError as error:
            if error.diagnostics.get("nonfinite_fields"):
                # A missing number cannot be used by transport or a mixer.
                # Only the existing, opt-in static-network restart is valid.
                if halted is not None or self.failure_recovery == "none":
                    raise
                return self._restart_native(error, settings, requests)
            if (
                error.native_code in RECOVERABLE_NATIVE_CODES
                and self.recovery_order == "restart_first"
                and self.failure_recovery != "none"
            ):
                try:
                    return self._restart_native(error, settings, requests)
                except HydraulicConvergenceError as retry_error:
                    if retry_error.native_code not in RECOVERABLE_NATIVE_CODES:
                        raise
                    exhausted = "cold_restart_budget_exhausted" in retry_error.diagnostics
                    seeded = self._try_forward_seed(settings, requests, error=retry_error)
                    if seeded is not None:
                        return seeded
                    if self.recovery_note:
                        reason = (
                            "fresh-retry budget exhausted at this physical time; no further fresh retry here"
                            if exhausted
                            else "fresh native retry also failed"
                        )
                        self.recovery_note(
                            f"HYDRAULICS: t={self.time_s} s; {reason}; "
                            "attempting validated pressure-reference fallback."
                        )
                    isolated = self._try_isolated_reference(retry_error, settings, requests)
                    if isolated is None:
                        raise
                    if not exhausted:
                        event = next(
                            e for e in reversed(self.recovery_events) if "strategy" not in e
                        )
                        event["reference_fallback_used"] = True
                        event["outcome"] = "REFERENCE_FALLBACK_PENDING_PHYSICAL_CHECKS"
                    return isolated
            else:
                if error.native_code in RECOVERABLE_NATIVE_CODES:
                    isolated = self._try_isolated_reference(error, settings, requests)
                    if isolated is not None:
                        return isolated
                if (
                    error.native_code not in RECOVERABLE_NATIVE_CODES
                    or self.failure_recovery == "none"
                ):
                    raise
                try:
                    return self._restart_native(error, settings, requests)
                except HydraulicConvergenceError as retry_error:
                    if retry_error.native_code in RECOVERABLE_NATIVE_CODES:
                        seeded = self._try_forward_seed(settings, requests, error=retry_error)
                        if seeded is not None:
                            return seeded
                    raise

    def _read_native_state(self, settings, requests, warning_start):
        warning_code = self._api.errcode
        self._solved = False
        node = self._node_indices
        link = self._link_indices
        get_node = self._api.ENgetnodevalue
        get_link = self._api.ENgetlinkvalue
        warnings = tuple(self._api.errcodelist[warning_start:])
        link_open = {n: bool(get_link(i, EN.STATUS)) for n, i in link.items()}
        native_status, warned_fcvs = self._read_native_status(link_open, warning_code)
        heads = {n: get_node(i, EN.HEAD) / self.length_scale for n, i in node.items()}
        pressures = {n: get_node(i, EN.PRESSURE) / self.length_scale for n, i in node.items()}
        demands = {n: get_node(i, EN.DEMAND) / (1000 * self.flow_scale) for n, i in node.items()}
        flows = {n: get_link(i, EN.FLOW) / (1000 * self.flow_scale) for n, i in link.items()}
        velocities = {n: get_link(i, EN.VELOCITY) / self.length_scale**0.5 for n, i in link.items()}
        for name, (source, physical) in self._boundaries.items():
            demands[physical] = 0.0
            pressures[physical] = heads[source] - self.wn.get_node(physical).elevation
            flows[name] = sum(
                (flows[n] if self.wn.get_link(n).start_node_name == physical else -flows[n])
                for n in self.wn.get_links_for_node(physical)
                if n != name
            )
            velocities[name] = 0.0  # No physical volume, length or velocity.
            link_open[name], native_status[name] = True, "BOUNDARY"
        state = HydraulicState(
            time_s=self.time_s,
            fixture_requests_m3_s={n: float(requests[n]) for n in self.fixture_ids},
            pump_requests_m3_s={n: float(requests[n]) for n in self.pump_ids},
            node_demand_m3_s=demands,
            node_head_m=heads,
            node_pressure_m=pressures,
            link_flow_m3_s=flows,
            link_velocity_m_s=velocities,
            link_open=link_open,
            fcv_setting_m3_s={
                n: get_link(link[n], EN.SETTING) / (1000 * self.flow_scale)
                for n in self.wn.valve_name_list
                if self.wn.get_link(n).valve_type == "FCV"
            },
            warnings=warnings,
            native_warning_code=warning_code if warnings else 0,
            native_warning_fcvs=warned_fcvs,
            link_status=native_status,
            status_detail_source=(
                "native_status_report" if self.detailed_status else "binary_status_getter"
            ),
        )
        # Keep the original return code. Reject only undefined numbers,
        # without applying a second pressure, flow or balance threshold.
        invalid = {}
        for field in ("node_head_m", "node_pressure_m", "node_demand_m3_s",
                      "link_flow_m3_s", "link_velocity_m_s", "fcv_setting_m3_s"):
            values = getattr(state, field)
            if not all(map(isfinite, values.values())):
                invalid[field] = [n for n, value in values.items() if not isfinite(value)]
        if invalid:
            raise self._capture_hydraulic_failure(
                settings, requests, warning_start, warning_code, nonfinite_fields=invalid
            )
        self._solved = True
        self._last_converged_state = state
        return state

    def interval_limit(self, *, maximum_interval_s=None) -> int:
        """Scheduled upper bound; native events can still shorten advance()."""
        remaining = self.schedule.duration_s - self.time_s
        if remaining == 0:
            return 0
        next_position = np.searchsorted(self.schedule.flows.index, self.time_s, side="right")
        next_sample = int(self.schedule.flows.index[next_position])
        limit = min(self.schedule.time_step_s, next_sample - self.time_s, remaining)
        if self._native_pattern_clock:
            # Keep thermal previews on the same side of the next change as EPANET.
            clock = self.wn.options.time
            period = int(clock.pattern_timestep)
            offset = int(clock.pattern_start)
            limit = min(limit, period - (self.time_s + offset) % period)
        if maximum_interval_s is not None:
            if (
                isinstance(maximum_interval_s, bool)
                or int(maximum_interval_s) != maximum_interval_s
                or maximum_interval_s < 1
            ):
                raise ValueError("maximum_interval_s must be a positive integer.")
            limit = min(limit, int(maximum_interval_s))
        return limit

    def advance(self, *, maximum_interval_s=None) -> int:
        """Advance the native clock and return the just-solved state's interval.

        EPANET may return a shorter interval for a native hydraulic event. Requests
        are held until the next sampled time. Always use the returned duration.
        """
        self._require_open()
        if not self._solved:
            raise RuntimeError("Call solve() before advance().")
        limit = self.interval_limit(maximum_interval_s=maximum_interval_s)
        if limit == 0:
            self.finished = True
            return 0
        if self._stationary_idle or self._discarded_native_trial:
            self.time_s += limit
            self._solved = False
            return limit
        if self._reference_session is not None:
            # Guards exclude native timed events, tanks and head/speed patterns.
            # The failed full native clock is not advanced. It is recreated at
            # the current absolute time before any later connected solve.
            self.time_s += limit
            self._solved = False
            return limit
        self._api.ENsettimeparam(EN.HYDSTEP, limit)
        interval = self._api.ENnextH()
        if interval <= 0 or interval > limit:
            raise RuntimeError(
                f"Unexpected EPANET hydraulic interval {interval}; maximum is {limit}."
            )
        self.time_s += interval
        self._solved = False
        return interval

    def _close_native_project(self):
        try:
            if self._hyd_open:
                self._api.ENcloseH()
        finally:
            self._hyd_open = False
            try:
                if self._api is not None:
                    self._api.ENclose()
            finally:
                self._api = None

    def close(self):
        """Release the native project and temporary files, including on errors."""
        try:
            self._close_native_project()
        finally:
            if self._temp is not None:
                self._temp.cleanup()
                self._temp = None

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            self.close()
        except Exception:
            if exc_type is None:
                raise
        return False


# Stationary intervals with a single, constant-head supply


def _idle_state(stepper):
    """Build a hydrostatic state only for the verified physical network class."""
    wn = stepper.wn
    if len(stepper.pump_ids) != 1:
        return None
    pump_id = stepper.pump_ids[0]
    if (
        len(wn.reservoir_name_list) != 1
        or wn.tank_name_list
        or list(wn.controls())
        or set(wn.pump_name_list) != {pump_id}
        or stepper.zero_fcv_mode != "closed"
    ):
        return None
    source = wn.get_node(wn.reservoir_name_list[0])
    if source.head_timeseries.pattern_name is not None or not isfinite(source.base_head):
        return None
    if any(
        getattr(node, "emitter_coefficient", None)
        or getattr(node, "leak", False)
        or getattr(node, "leak_status", False)
        for _, node in wn.junctions()
    ):
        return None
    statuses = {}
    for name, link in wn.links():
        if link.link_type == "Pipe":
            status = str(link.initial_status).upper()
            if status not in {"OPEN", "CLOSED"}:
                return None
            # Both open and closed check-valve inequalities admit equal head.
            statuses[name] = "BOUNDARY" if name in stepper._boundaries else status
        elif link.link_type == "Pump" or (link.link_type == "Valve" and link.valve_type == "FCV"):
            statuses[name] = "CLOSED"
        else:
            return None
    head = float(source.base_head)
    pressures = {n: head - float(node.elevation) for n, node in wn.junctions()}
    if any(not isfinite(p) or p < 0 for p in pressures.values()):
        return None
    pressures.update({source.name: 0.0})
    if set(pressures) != set(wn.node_name_list):
        return None
    zero_links = dict.fromkeys(wn.link_name_list, 0.0)
    return HydraulicState(
        time_s=0,
        fixture_requests_m3_s=dict.fromkeys(stepper.fixture_ids, 0.0),
        pump_requests_m3_s={pump_id: 0.0},
        node_demand_m3_s=dict.fromkeys(wn.node_name_list, 0.0),
        node_head_m=dict.fromkeys(wn.node_name_list, head),
        node_pressure_m=pressures,
        link_flow_m3_s=zero_links,
        link_velocity_m_s=zero_links.copy(),
        link_open={n: status != "CLOSED" for n, status in statuses.items()},
        fcv_setting_m3_s=dict.fromkeys(wn.valve_name_list, 0.0),
        warnings=(),
        link_status=statuses,
        status_detail_source="static_zero_flow",
    )


def _all_zero(values):
    return all(isinstance(q, Real) and not isinstance(q, bool) and q == 0 for q in values)


# ==========================================================================
# Pressure recovery for isolated components
# ==========================================================================

SOURCE_EQUILIBRIUM_IMPLEMENTATION = "contact_source_equilibrium_v3_port_commands"


def _solve_external_state(
    wn, isolated_nodes, settings, requests, pumps, boundary_links=(), cache=None, *, open_fcvs=()
):
    """Solve actual external supply losses with isolated inlet CVs disconnected.

    The pumped component must have no fixture demand or positive FCV crossing
    its boundary. No virtual source supplies the external draw. Source-contact
    heads come from this separate native solve, never from an old iterate.
    """
    import pandas as pd

    from .inputs import sample_patterns

    # One-entry session cache: FCV split trials inside the loop do not alter the
    # external cold draw. Recompute on any external request, head or pipe change.
    external_nodes = set(wn.node_name_list) - set(isolated_nodes)
    key = (
        tuple(sorted(isolated_nodes)),
        tuple(sorted(boundary_links)),
        tuple(sorted(open_fcvs)),
        tuple(sorted((n, float(q)) for n, q in requests.items() if n in external_nodes)),
        tuple(
            sorted(
                (n, float(q))
                for n, q in settings.items()
                if wn.get_link(n).start_node_name in external_nodes
                and wn.get_link(n).end_node_name in external_nodes
            )
        ),
        tuple(sorted((n, float(q)) for n, q in pumps.items())),
        tuple(
            (
                n,
                float(getattr(node, "elevation", 0)),
                float(node.base_head) if n in wn.reservoir_name_list else None,
            )
            for n, node in wn.nodes()
            if n in external_nodes
        ),
        tuple(
            (n, link.start_node_name, link.end_node_name, repr(link.to_dict()))
            for n, link in wn.links()
            if link.start_node_name in external_nodes and link.end_node_name in external_nodes
        ),
        repr(dict(wn.options.hydraulic)),
    )
    if cache is not None and cache.get("key") == key:
        return dict(cache["state"], native_solves=0)
    external = deepcopy(wn)
    for name, link in list(external.links()):
        if link.start_node_name in isolated_nodes or link.end_node_name in isolated_nodes:
            external.remove_link(name)
    for name in isolated_nodes:
        external.remove_node(name)
    for name, request in pumps.items():
        if name in external.pump_name_list and request > 0:
            raise ReferenceNotApplicable(
                "A running external pump is outside the passive cold-network recovery scope."
            )
    external_requests = {
        n: float(q) for n, q in requests.items() if n in external.junction_name_list
    }
    if not external.reservoir_name_list or not external_requests:
        raise ReferenceNotApplicable(
            "The external demand network needs actual source reservoirs and demands."
        )
    # Preserve stopped pumps even when their INP default is OPEN.
    commands = {n: pumps[n] for n in external.pump_name_list}
    schedule = sample_patterns(
        pd.DataFrame([external_requests | commands], index=[0]), 1, 0, note=None
    )
    external_settings = {n: float(q) for n, q in settings.items() if n in external.valve_name_list}
    # An open inlet still has a requested share. Applying that share as a
    # setting here would turn the open valve into a second regulator.
    for name in open_fcvs:
        if name in external_settings:
            external.get_link(name).initial_status = "OPEN"
            del external_settings[name]
    try:
        with HydraulicStepper(
            external,
            schedule,
            detailed_status=True,
            numerical_length_scale=10,
            zero_fcv_mode="closed",
            boundary_links=[n for n in boundary_links if n in external.link_name_list],
        ) as step:
            state = step.solve(external_settings)
    except Exception as exc:
        raise ReferenceNotApplicable(f"External cold-network native solve failed: {exc}") from exc
    # Use the native warning code, independent of the toolkit message text.
    # A valve delivery warning retains the actual flows and heads. Other
    # warnings still invalidate this reduced external-network recovery.
    if state.warnings and state.native_warning_code != 5:
        raise ReferenceNotApplicable("External cold-network solve returned native warnings.")
    if not all(
        math.isfinite(v)
        for values in (state.node_head_m, state.link_flow_m3_s, state.node_demand_m3_s)
        for v in values.values()
    ):
        raise ReferenceNotApplicable("External cold-network solution contains nonfinite values.")
    # This external subnetwork is solved unchanged by EPANET. Extra checks
    # describe the result; they cannot veto native success. Equivalence checks
    # on the reconstructed pumped component remain a separate obligation.
    diagnostics = []
    for name, request in external_requests.items():
        if abs(state.node_demand_m3_s[name] - request) > 2e-8:
            diagnostics.append(f"{name}: external fixture flow not supplied.")
    for name in external.valve_name_list:
        request = settings[name]
        if abs(state.link_flow_m3_s[name] - request) > 2e-8 + 1e-3 * abs(request):
            diagnostics.append(f"{name}: external FCV request not achieved.")
        link = external.get_link(name)
        if request > 0 and (
            state.link_status[name] == "CLOSED"
            or state.node_head_m[link.start_node_name] - state.node_head_m[link.end_node_name]
            < -1e-5
        ):
            diagnostics.append(f"{name}: invalid external FCV status or head difference.")
    for name, link in external.pipes():
        if link.check_valve and (
            state.link_flow_m3_s[name] < -2e-8
            or (
                not state.link_open[name]
                and state.node_head_m[link.start_node_name] - state.node_head_m[link.end_node_name]
                > 1e-5
            )
        ):
            diagnostics.append(f"{name}: invalid external check-valve state.")
    for name in external.junction_name_list:
        residual = external_requests.get(name, 0.0)
        for link_name in external.get_links_for_node(name):
            link = external.get_link(link_name)
            residual += state.link_flow_m3_s[link_name] * (
                1 if link.start_node_name == name else -1
            )
        if abs(residual) > 2e-8:
            diagnostics.append(f"{name}: external continuity not achieved.")
    answer = dict(
        node_head_m=state.node_head_m,
        node_demand_m3_s=state.node_demand_m3_s,
        fcv_setting_m3_s=state.fcv_setting_m3_s,
        native_code=state.native_warning_code,
        link_flow_m3_s=state.link_flow_m3_s,
        link_open=state.link_open,
        link_status=state.link_status,
        fixture_flow_m3_s=sum(external_requests.values()),
        native_solves=1,
        warnings=tuple(state.warnings),
        diagnostics=diagnostics,
    )
    if cache is not None:
        cache.update(key=key, state=answer)
    return answer


class ReferenceNotApplicable(ValueError):
    pass


def propose_zero_exchange_cv_cutset(wn, failure, settings, pump_requests):
    """Propose a joint source-CV closure for failed pure-circulation states.

    Failed flow signs cannot identify a zero-exchange source boundary. Find a
    minimum set of conducting CVs separating real sources from running pumps
    and positive FCV ports, without cutting any other link type. This is only
    an active-set proposal; the reference solver must still establish source
    contact heads, native convergence and every original-equation check.
    """
    import networkx as nx

    if any(q != 0 for q in failure.get("fixture_requests_m3_s", {}).values()):
        return []
    observed = failure.get("failed_iteration_links_not_a_solution", {})
    if set(observed) != set(wn.link_name_list) or not wn.reservoir_name_list:
        return []
    pumps = {n for n, q in pump_requests.items() if q > 0}
    if not pumps:
        return []
    conducting = {n: bool(observed[n]["conducting"]) for n in wn.link_name_list}
    # Mirror the reference session's explicit current port/pump requests.
    for n, q in settings.items():
        conducting[n] = q > 0
    for n, q in pump_requests.items():
        conducting[n] = q > 0
    cvs = {n for n, p in wn.pipes() if p.check_valve and conducting[n]}
    if not cvs:
        return []
    protected_links = pumps | {n for n, q in settings.items() if q > 0}
    protected_nodes = {
        node
        for n in protected_links
        for node in (wn.get_link(n).start_node_name, wn.get_link(n).end_node_name)
    }
    # Any cut using a non-CV costs more than closing every candidate CV.
    uncuttable = len(cvs) + 1
    graph = nx.DiGraph()
    graph.add_nodes_from(wn.node_name_list)

    def add_capacity(a, b, capacity):
        old = graph.get_edge_data(a, b, {}).get("capacity", 0)
        graph.add_edge(a, b, capacity=old + capacity)

    for n, link in wn.links():
        if conducting[n]:
            capacity = 1 if n in cvs else uncuttable
            a, b = link.start_node_name, link.end_node_name
            # Both directions express connectivity, not hydraulic flow.
            # Sum capacities so parallel pipes cannot overwrite each other.
            add_capacity(a, b, capacity)
            add_capacity(b, a, capacity)
    source, sink = object(), object()
    for n in wn.reservoir_name_list:
        add_capacity(source, n, uncuttable)
    for n in protected_nodes:
        add_capacity(n, sink, uncuttable)
    cost, (outside, inside) = nx.minimum_cut(graph, source, sink)
    if not 0 < cost < uncuttable:
        return []
    return sorted(
        n
        for n in cvs
        if (wn.get_link(n).start_node_name in outside) != (wn.get_link(n).end_node_name in outside)
    )


def _components(wn, conducting, active):
    neighbours = {n: set() for n in wn.node_name_list}
    for name, link in wn.links():
        if conducting[name] and name not in active:
            a, b = link.start_node_name, link.end_node_name
            neighbours[a].add(b)
            neighbours[b].add(a)
    remaining, groups = set(neighbours), []
    while remaining:
        stack, group = [min(remaining)], set()
        while stack:
            name = stack.pop()
            if name in group:
                continue
            group.add(name)
            stack.extend(neighbours[name] - group)
        remaining -= group
        groups.append(group)
    return groups


def detect_isolated_plans(
    wn,
    failure,
    *,
    active_hypothesis=None,
    assumed_reference_heads=None,
    source_equilibrium=False,
    external_cache=None,
):
    """Return automatically located eligible components, or [] if connected.

    External cold demand is solved against the actual source. Native controls,
    other regulating valve types and uncertain positive-FCV states are rejected.
    It does not assume that every native failure is an isolated-loop problem.
    """
    if wn.options.hydraulic.headloss != "D-W" or wn.tank_name_list or list(wn.controls()):
        raise ReferenceNotApplicable(
            "Requires static D-W, no free-surface tanks or native controls."
        )
    if any(n.head_timeseries.pattern_name for _, n in wn.reservoirs()):
        raise ReferenceNotApplicable("Patterned source heads require a timed calculation.")
    if any(n.emitter_coefficient for _, n in wn.junctions()):
        raise ReferenceNotApplicable("Emitters require a separate mass/pressure treatment.")
    if any(v.valve_type != "FCV" for _, v in wn.valves()):
        raise ReferenceNotApplicable("Pressure recovery supports FCVs only.")
    settings = failure["requested_fcv_flows_m3_s"]
    if set(settings) != set(wn.valve_name_list):
        raise ReferenceNotApplicable("The saved requests must cover every FCV exactly.")
    previous = failure.get("last_converged_state", {})
    observations = failure.get("failed_iteration_links_not_a_solution", {})
    if set(observations) != set(wn.link_name_list):
        raise ReferenceNotApplicable(
            "A complete failed-iteration conducting-state map is required."
        )
    requests = failure["fixture_requests_m3_s"]
    pumps = failure["pump_requests_m3_s"]
    if set(pumps) != set(wn.pump_name_list):
        raise ReferenceNotApplicable("Pressure recovery requires a command for each pump.")
    for mapping in (settings, requests, pumps):
        if any(
            isinstance(q, bool) or not isinstance(q, (int, float)) or not math.isfinite(q) or q < 0
            for q in mapping.values()
        ):
            raise ReferenceNotApplicable("Saved requests must be finite, nonnegative SI flows.")
    loaded_external = any(q != 0 for q in requests.values())
    if loaded_external and not source_equilibrium:
        raise ReferenceNotApplicable("This experiment is limited to zero fixture demands.")
    conducting = {n: bool(observations[n]["conducting"]) for n in wn.link_name_list}
    # Only regulating ports are replaced by balanced flow pairs. An open
    # port connects the two pressure regions and retains its own resistance.
    open_fcvs = set(failure.get("open_fcvs", ()))
    if any(
        name not in settings or not settings[name] or not conducting[name] for name in open_fcvs
    ):
        raise ReferenceNotApplicable("Open ports require a positive request and a conducting link.")
    active = set()
    for name, q in settings.items():
        if name in open_fcvs:
            continue
        if q > 0:
            if not conducting[name] or (
                previous.get("link_status", {}).get(name) != "ACTIVE"
                and name not in (active_hypothesis or ())
            ):
                raise ReferenceNotApplicable(
                    f"{name}: no supported ACTIVE hypothesis for this positive FCV."
                )
            active.add(name)
        elif conducting[name]:
            raise ReferenceNotApplicable(f"{name}: zero-request port must be explicitly closed.")
    groups = _components(wn, conducting, active)
    fixed = set(wn.reservoir_name_list)
    candidates = [
        g
        for g in groups
        if not g & fixed
        and any(
            conducting[n]
            and pumps.get(n, 0) > 0
            and p.start_node_name in g
            and p.end_node_name in g
            for n, p in wn.pumps()
        )
    ]
    if not candidates:
        return []
    isolated_nodes = set().union(*candidates)
    if any(requests.get(n, 0.0) != 0 for n in isolated_nodes):
        raise ReferenceNotApplicable(
            "A demanded isolated component cannot be supplied by a zero-exchange reference."
        )
    for name, q in settings.items():
        link = wn.get_link(name)
        if q > 0 and (
            (link.start_node_name in isolated_nodes) != (link.end_node_name in isolated_nodes)
        ):
            raise ReferenceNotApplicable(
                "An active FCV crosses the isolated component; demanded circulation needs a full-network solution."
            )
    external_state = (
        _solve_external_state(
            wn,
            isolated_nodes,
            settings,
            requests,
            pumps,
            failure.get("boundary_links", ()),
            external_cache,
            open_fcvs=open_fcvs,
        )
        if loaded_external
        else None
    )
    # Heads for the external cold network are obtained from its actual constant
    # reservoirs, not from values observed during the failed native iteration.
    # The zero-demand, no-external-pump/passive topology guard makes this valid.
    external_heads = {}
    for group in groups:
        sources = group & fixed
        if not sources:
            continue
        if any(
            conducting[n] and p.start_node_name in group and p.end_node_name in group
            for n, p in wn.pumps()
        ):
            raise ReferenceNotApplicable(
                "A loaded external pump network requires its own solved heads."
            )
        heads = [float(wn.get_node(n).base_head) for n in sources]
        if max(heads) - min(heads) > 1e-10:
            raise ReferenceNotApplicable(
                "Unequal external source heads require an external-network solve."
            )
        external_heads.update(
            {n: (external_state["node_head_m"][n] if external_state else heads[0]) for n in group}
        )
    old_conducting = previous.get("link_open", {})
    old_status = previous.get("link_status", {})
    if not source_equilibrium and set(old_conducting) != set(wn.link_name_list):
        raise ReferenceNotApplicable(
            "A prior source-connected state is required to choose the pressure level."
        )
    old_groups = (
        _components(wn, old_conducting, {n for n in settings if old_status.get(n) == "ACTIVE"})
        if set(old_conducting) == set(wn.link_name_list)
        else []
    )
    plans = []
    for group in sorted(candidates, key=lambda g: min(g)):
        running = sorted(
            n
            for n, p in wn.pumps()
            if conducting[n]
            and pumps.get(n, 0) > 0
            and p.start_node_name in group
            and p.end_node_name in group
        )
        anchor = wn.get_link(running[0]).start_node_name
        source_connected = any(anchor in old and old & fixed for old in old_groups)
        anchor_head = previous.get("node_head_m", {}).get(anchor)
        if source_equilibrium:
            selection = "source_equilibrium"
            basis = "source-connected zero-demand steady equilibrium; actual external source head"
            anchor_head = float(next(iter(external_heads.values())))
        elif source_connected and anchor_head is not None and math.isfinite(anchor_head):
            selection = "preserve_source_connected_head"
            basis = "last source-connected native state; assumed trapped pressure, not an expansion model"
        else:
            # An already isolated prior iterate cannot establish absolute head.
            # Start near the actual source level, then choose the limiting
            # closed-inlet equilibrium explicitly, instead of inheriting an
            # arbitrary potentially floating native pressure.
            selection = "closed_inlet_equilibrium"
            basis = "closed-inlet equilibrium with actual source heads; trapped pressure unknown and assumed"
            anchor_head = float(next(iter(external_heads.values())))
        if not source_equilibrium and anchor in (assumed_reference_heads or {}):
            anchor_head = float(assumed_reference_heads[anchor])
            if not math.isfinite(anchor_head):
                raise ReferenceNotApplicable("The held isolated reference head must be finite.")
            selection = "preserve_source_connected_head"
            basis = "held isolated reference; assumed trapped pressure, not an expansion model"
        injections = {n: 0.0 for n in group}
        internal_active, closed_cvs = [], []
        physical_links = []
        for name, link in wn.links():
            a, b = link.start_node_name, link.end_node_name
            inside_a, inside_b = a in group, b in group
            if name in active and (inside_a or inside_b):
                if not (inside_a and inside_b):
                    raise ReferenceNotApplicable(
                        "An active FCV crosses reference components; coupled pressure levels need treatment."
                    )
                injections[a] += settings[name]
                injections[b] -= settings[name]
                internal_active.append(name)
            elif conducting[name] and inside_a and inside_b:
                physical_links.append(name)
            elif (
                not conducting[name]
                and (inside_a or inside_b)
                and link.link_type == "Pipe"
                and link.check_valve
            ):
                outside = b if inside_a else a
                if inside_a != inside_b and outside not in external_heads:
                    raise ReferenceNotApplicable(
                        f"{name}: the outside pressure level is not established."
                    )
                closed_cvs.append(
                    dict(ID=name, start=a, end=b, outside_head_m=external_heads.get(outside))
                )
        if abs(math.fsum(injections.values())) > 1e-14:
            raise ReferenceNotApplicable(
                "The isolated component has an unbalanced prescribed volume flow."
            )
        if injections[anchor] != 0:
            raise ReferenceNotApplicable(
                "The automatically chosen anchor must have no imposed boundary flow."
            )
        plans.append(
            dict(
                nodes=sorted(group),
                physical_links=sorted(physical_links),
                active_fcvs=sorted(internal_active),
                closed_cvs=closed_cvs,
                demands_m3_s=injections,
                anchor=anchor,
                preferred_anchor_head_m=float(anchor_head),
                reference_selection=selection,
                reference_basis=basis,
                running_pumps=running,
                settings_m3_s={n: settings[n] for n in internal_active},
                prior_reference_time_s=previous.get("time_s"),
                failed_time_s=failure.get("time_s"),
            )
        )
        plans[-1]["external_heads_m"] = external_heads
        plans[-1]["external_state"] = external_state
    return plans


def _component_network(wn, plan, anchor_head_m):
    component = wntr.network.WaterNetworkModel()
    for section in wn.options.to_dict():
        setattr(component.options, section, deepcopy(getattr(wn.options, section)))
    component.options.time.duration = 0
    component.options.hydraulic.inpfile_units = "LPS"
    component.options.hydraulic.demand_model = "DDA"
    component.options.hydraulic.demand_multiplier = 1
    component.options.hydraulic.pattern = None
    component.options.quality.parameter = "NONE"
    for name in plan["nodes"]:
        node = wn.get_node(name)
        if name == plan["anchor"]:
            component.add_reservoir(name, base_head=anchor_head_m, coordinates=node.coordinates)
        else:
            component.add_junction(
                name,
                base_demand=plan["demands_m3_s"][name],
                elevation=node.elevation,
                coordinates=node.coordinates,
            )
    for name in plan["physical_links"]:
        link = wn.get_link(name)
        if link.link_type == "Pipe":
            component.add_pipe(
                name,
                link.start_node_name,
                link.end_node_name,
                length=link.length,
                diameter=link.diameter,
                roughness=link.roughness,
                minor_loss=link.minor_loss,
                check_valve=link.check_valve,
                initial_status="OPEN",
            )
        elif link.link_type == "Valve":
            # Only fully open FCVs are present among the physical links.
            component.add_valve(
                name, link.start_node_name, link.end_node_name, diameter=link.diameter,
                valve_type="FCV", minor_loss=link.minor_loss, initial_setting=0.0,
                initial_status="OPEN",
            )
        else:
            if link.pump_type != "HEAD" or link.speed_pattern_name:
                raise ReferenceNotApplicable("Only fixed-speed head-curve pumps are covered.")
            curve = wn.get_curve(link.pump_curve_name)
            if curve.name not in component.curve_name_list:
                component.add_curve(curve.name, "HEAD", list(curve.points))
            component.add_pump(
                name,
                link.start_node_name,
                link.end_node_name,
                pump_type="HEAD",
                pump_parameter=curve.name,
                speed=link.base_speed,
                initial_status="OPEN",
            )
    return component


def solve_component(wn, plan, folder, *, anchor_head_m=None, scale=10.0):
    """One native static solve, retaining SI public results and physical inputs."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    head = plan["preferred_anchor_head_m"] if anchor_head_m is None else float(anchor_head_m)
    if not math.isfinite(head) or not math.isfinite(scale) or scale < 1:
        raise ValueError("Finite head and scale >= 1 are required.")
    model = _component_network(wn, plan, head)
    # Solve in head coordinates centred on the private reference. Subtract the
    # same constant from all heads AND elevations, preserving every pressure,
    # head difference and hydraulic equation. This reduces cancellation in the
    # very conductive, large heater pipes when the component has zero-flow legs.
    # Same static Darcy-Weisbach similarity transform as HydraulicStepper.
    qscale = scale**2.5
    for _, n in model.nodes():
        if n.node_type == "Reservoir":
            n.base_head = (n.base_head - head) * scale
        else:
            n.elevation = (n.elevation - head) * scale
            for d in n.demand_timeseries_list:
                d.base_value *= qscale
    for _, p in model.pipes():
        p.length *= scale
        p.diameter *= scale
        p.roughness *= scale
    for _, valve in model.valves():
        valve.diameter *= scale
    for _, c in model.curves():
        c.points = [(q * qscale, h * scale) for q, h in c.points]
    model.options.hydraulic.viscosity *= scale**1.5
    model.options.hydraulic.headerror *= scale
    model.options.hydraulic.flowchange *= qscale
    prefix = str(folder / "component")
    wntr.network.write_inpfile(model, prefix + ".inp", units="LPS")
    # Use live double-precision toolkit values, like the full-network baseline.
    # EPANET's binary result file stores single-precision values and is unsuitable
    # for comparing sub-millimetre head differences between two formulations.
    api = ENepanet(version=2.2)
    project_open = hyd_open = False
    try:
        api.ENopen(prefix + ".inp", prefix + ".rpt", prefix + ".bin")
        project_open = True
        if api.ENgetflowunits() != int(FlowUnits.LPS):
            raise RuntimeError("The private static project must use LPS.")
        api.errcode = api.ENlib.EN_setstatusreport(api._project, ctypes.c_int(2))
        api._error()
        api.ENopenH()
        hyd_open = True
        api.ENinitH(10)
        solved_time = api.ENrunH()
        if api.errcode in (1, 2):
            raise RuntimeError(
                f"Private hydraulic snapshot did not converge (native warning {api.errcode})."
            )
        if solved_time != 0:
            raise RuntimeError("A static component solve must remain at time zero.")
        nodes = {n: api.ENgetnodeindex(n) for n in plan["nodes"]}
        links = {n: api.ENgetlinkindex(n) for n in plan["physical_links"]}
        relative_heads = {n: api.ENgetnodevalue(i, EN.HEAD) / scale for n, i in nodes.items()}
        heads = {n: value + head for n, value in relative_heads.items()}
        flows = {n: api.ENgetlinkvalue(i, EN.FLOW) / (1000 * qscale) for n, i in links.items()}
        opened = {n: bool(api.ENgetlinkvalue(i, EN.STATUS)) for n, i in links.items()}
        exchange = api.ENgetnodevalue(nodes[plan["anchor"]], EN.DEMAND) / (1000 * qscale)
    finally:
        try:
            if hyd_open:
                api.ENcloseH()
        finally:
            if project_open:
                api.ENclose()
    return dict(
        anchor=plan["anchor"],
        anchor_head_m=head,
        node_head_m=heads,
        link_flow_m3_s=flows,
        link_open=opened,
        reference_exchange_m3_s=exchange,
        node_relative_head_m=relative_heads,
        head_coordinate_origin_m=head,
        result_precision="live toolkit double",
        numerical_length_scale=scale,
        thermal_run=False,
    )


def admissible_reference_interval(wn, plan, solved, *, tolerance_m=1e-5):
    """Allowed uniform head offsets from all closed CV boundary inequalities."""
    lower, upper = -math.inf, math.inf
    nodes = set(plan["nodes"])
    bounds = []
    for cv in plan["closed_cvs"]:
        a, b = cv["start"], cv["end"]
        if a in nodes and b in nodes:
            gap = solved["node_head_m"][a] - solved["node_head_m"][b]
            if gap > tolerance_m:
                return dict(
                    feasible=False,
                    reason=f"{cv['ID']}: an internal closed CV should open",
                    bounds=bounds,
                )
        elif b in nodes:
            bound = cv["outside_head_m"] - solved["node_head_m"][b]
            lower = max(lower, bound)
            bounds.append(dict(ID=cv["ID"], offset_min_m=bound))
        else:
            bound = cv["outside_head_m"] - solved["node_head_m"][a]
            upper = min(upper, bound)
            bounds.append(dict(ID=cv["ID"], offset_max_m=bound))
    return dict(feasible=lower <= upper, offset_min_m=lower, offset_max_m=upper, bounds=bounds)


def choose_reference_head(wn, plan, solved):
    interval = admissible_reference_interval(wn, plan, solved)
    if not interval["feasible"]:
        raise ReferenceNotApplicable(
            "The hypothesised closed-CV set has no admissible pressure level."
        )
    # Prefer the previous source-connected pressure level. If a CV would open,
    # project to the nearest admissible boundary and record this assumption.
    if plan.get("reference_selection") == "closed_inlet_equilibrium":
        offset = interval["offset_min_m"]
        if not math.isfinite(offset):
            raise ReferenceNotApplicable(
                "No finite source-adjacent closed-inlet equilibrium is available."
            )
    else:
        offset = min(max(0.0, interval["offset_min_m"]), interval["offset_max_m"])
    return solved["anchor_head_m"] + offset, interval


def assess_component(wn, plan, solved, *, flow_atol=2e-8, head_atol=1e-5):
    issues, cv_rows, port_rows = [], [], []
    heads, flows = solved["node_head_m"], solved["link_flow_m3_s"]
    if not all(
        math.isfinite(x)
        for x in (*heads.values(), *flows.values(), solved["reference_exchange_m3_s"])
    ):
        return dict(status="NONFINITE_SOLUTION", issues=["Nonfinite hydraulic result"])
    # A contact can also be the upstream node of an ACTIVE FCV. Replacing that
    # FCV by its normal withdrawal/injection pair omits the reservoir node's
    # prescribed withdrawal. Separate that exact known port balance from any
    # additional reference exchange; original physical continuity is still
    # checked at every node below, including the contact itself.
    port_balance = float(plan.get("anchor_demand_accounting_m3_s", 0.0))
    reference_exchange = solved["reference_exchange_m3_s"] - port_balance
    if abs(reference_exchange) > flow_atol:
        issues.append("Numerical reference supplies/absorbs non-negligible water")
    residual = dict(plan["demands_m3_s"])
    for name, q in flows.items():
        link = wn.get_link(name)
        residual[link.start_node_name] += q
        residual[link.end_node_name] -= q
        if not solved["link_open"][name]:
            issues.append(
                f"{name}: extracted conducting link changed to CLOSED; active set needs reconsideration"
            )
        if (link.link_type == "Pump" or getattr(link, "check_valve", False)) and q < -flow_atol:
            issues.append(f"{name}: reverse flow through a one-way device")
        if name in plan["running_pumps"]:
            # Check the sign of each running pump independently. Multiple
            # pumps need separate target-flow checks.
            if q <= flow_atol:
                issues.append(f"{name}: running pump has no positive circulation")
    if max(abs(v) for v in residual.values()) > flow_atol:
        issues.append("Original continuity equation fails, including at the anchor")
    nodes = set(plan["nodes"])
    for cv in plan["closed_cvs"]:
        a, b = cv["start"], cv["end"]
        ha = heads[a] if a in nodes else cv["outside_head_m"]
        hb = heads[b] if b in nodes else cv["outside_head_m"]
        gap = ha - hb
        cv_rows.append(
            dict(
                ID=cv["ID"],
                flow_Lmin=0.0,
                forward_head_difference_m=gap,
                consistent_closed=gap <= head_atol,
            )
        )
        if gap > head_atol:
            issues.append(f"{cv['ID']}: closed CV has a forward opening pressure")
    for name in plan["active_fcvs"]:
        valve = wn.get_link(name)
        q = plan["settings_m3_s"][name]
        minimum_loss = epanet22_open_loss_head_m(q, valve.diameter, valve.minor_loss)
        available = heads[valve.start_node_name] - heads[valve.end_node_name]
        feasible = available + head_atol >= minimum_loss
        port_rows.append(
            dict(
                ID=name,
                setting_Lmin=q * 60000,
                available_drop_m=available,
                minimum_open_drop_m=minimum_loss,
                regulating_feasible=feasible,
            )
        )
        if not feasible:
            issues.append(f"{name}: insufficient differential head for the requested FCV flow")
    pressure = {n: heads[n] - wn.get_node(n).elevation for n in plan["nodes"]}
    return dict(
        status="PASS_ISOLATED_EQUATIONS" if not issues else "FAILED_PHYSICAL_CHECKS",
        issues=issues,
        closed_cv_checks=cv_rows,
        active_fcv_checks=port_rows,
        reference_exchange_Lmin=reference_exchange * 60000,
        raw_reference_exchange_Lmin=solved["reference_exchange_m3_s"] * 60000,
        imposed_anchor_port_balance_Lmin=port_balance * 60000,
        maximum_continuity_error_Lmin=max(abs(v) for v in residual.values()) * 60000,
        minimum_assumed_pressure_head_m=min(pressure.values()),
        absolute_pressure_basis=plan["reference_basis"],
        absolute_pressure_validated=False,
    )


def compare_references(wn, plan, first, second, *, flow_atol=2e-8, head_atol=2e-5):
    dq = max(
        abs(first["link_flow_m3_s"][n] - second["link_flow_m3_s"][n])
        for n in plan["physical_links"]
    )
    dloss = max(
        abs(
            (
                first["node_head_m"][wn.get_link(n).start_node_name]
                - first["node_head_m"][wn.get_link(n).end_node_name]
            )
            - (
                second["node_head_m"][wn.get_link(n).start_node_name]
                - second["node_head_m"][wn.get_link(n).end_node_name]
            )
        )
        for n in plan["physical_links"]
    )
    offset = second["anchor_head_m"] - first["anchor_head_m"]
    uniform = max(
        abs(second["node_head_m"][n] - first["node_head_m"][n] - offset) for n in plan["nodes"]
    )
    return dict(
        passed=dq <= flow_atol and dloss <= head_atol and uniform <= head_atol,
        anchor_shift_m=offset,
        maximum_flow_difference_Lmin=dq * 60000,
        maximum_headloss_difference_m=dloss,
        maximum_nonuniform_head_shift_m=uniform,
    )


def source_contacts(wn, plan):
    """Find inlet CVs and trace their passive feed legs to the circulation core.

    ACTIVE FCVs are included as real topological links here, even though their
    equations are represented by balanced port flows in the private solve.
    Pruning tree ends locates the first circulation junction beyond, e.g.,
    stagnant upstream heaters. Actual zero feed flow is verified after solving.
    """
    nodes = set(plan["nodes"])
    edges = set(plan["physical_links"]) | set(plan["active_fcvs"])
    neighbours = {n: [] for n in nodes}
    for name in edges:
        link = wn.get_link(name)
        a, b = link.start_node_name, link.end_node_name
        neighbours[a].append((b, name))
        neighbours[b].append((a, name))
    degree = {n: len(rows) for n, rows in neighbours.items()}
    removed, queue = set(), deque(n for n in nodes if degree[n] < 2)
    while queue:
        node = queue.popleft()
        if node in removed:
            continue
        removed.add(node)
        for other, _ in neighbours[node]:
            if other not in removed:
                degree[other] -= 1
                if degree[other] < 2:
                    queue.append(other)
    core = nodes - removed
    if not core:
        raise ReferenceNotApplicable(
            "No closed circulating path is available for a source equilibrium."
        )
    contacts = []
    for cv in sorted(plan["closed_cvs"], key=lambda c: c["ID"]):
        if cv["start"] in nodes or cv["end"] not in nodes:
            continue
        start = cv["end"]
        pending = deque([(start, [start], [])])
        seen, found = set(), {}
        while pending:
            node, path_nodes, path_links = pending.popleft()
            if node in seen:
                continue
            seen.add(node)
            if node in core:
                found[node] = (path_nodes, path_links)
                continue
            for other, name in sorted(neighbours[node]):
                if other not in seen:
                    pending.append((other, path_nodes + [other], path_links + [name]))
        if len(found) != 1:
            raise ReferenceNotApplicable(
                f"{cv['ID']}: a unique passive source-to-loop contact was not found."
            )
        contact, (path_nodes, path_links) = next(iter(found.items()))
        contacts.append(
            dict(
                source_cv=cv["ID"],
                source_node=cv["start"],
                attachment_node=start,
                contact_node=contact,
                source_head_m=float(cv["outside_head_m"]),
                feed_path_nodes=path_nodes,
                feed_path_links=path_links,
            )
        )
    if not contacts:
        raise ReferenceNotApplicable(
            "No source-facing inlet CV establishes a source-equilibrium boundary."
        )
    return contacts


def solve_source_equilibrium(wn, plan, folder, *, preferred_contact=None, scale=10.0):
    """One accepted contact reference; at most one extra solve when it switches.

    Start with the cached contact (or a deterministic first candidate). Its
    native solution provides all relative path losses for the current split.
    If another inlet would need to open, re-anchor there at its actual source
    head. Intermediate candidates are never accepted hydraulic/thermal states.
    """
    candidates = source_contacts(wn, plan)
    # Two parallel inlet check valves can reach the same loop junction
    # from different supply heads. Use the limiting inlet at that junction.
    first_node = preferred_contact or candidates[0]["contact_node"]
    chosen = max(
        (c for c in candidates if c["contact_node"] == first_node),
        key=lambda c: c["source_head_m"],
        default=candidates[0],
    )
    final_plan = deepcopy(plan)

    def solve_at(candidate):
        final_plan.update(
            anchor=candidate["contact_node"],
            preferred_anchor_head_m=candidate["source_head_m"],
            reference_selection="source_equilibrium",
            reference_basis="source-connected zero-demand steady equilibrium; actual external source head",
            anchor_demand_accounting_m3_s=plan["demands_m3_s"][candidate["contact_node"]],
        )
        return solve_component(
            wn, final_plan, folder, anchor_head_m=candidate["source_head_m"], scale=scale
        )

    solved = solve_at(chosen)
    solves = 1
    # A uniform head offset leaves every relative loss unchanged. With possibly
    # different external source heads, the most restrictive inlet is the one
    # with the largest source-minus-contact head deficit.
    limiting = max(
        candidates, key=lambda c: c["source_head_m"] - solved["node_head_m"][c["contact_node"]]
    )
    deficit = limiting["source_head_m"] - solved["node_head_m"][limiting["contact_node"]]
    if limiting["source_cv"] != chosen["source_cv"] and deficit > 1e-5:
        chosen = limiting
        solved = solve_at(chosen)
        solves += 1
    checked = assess_component(wn, final_plan, solved)
    if checked["status"] != "PASS_ISOLATED_EQUATIONS":
        raise ReferenceNotApplicable("Source equilibrium rejected: " + "; ".join(checked["issues"]))
    rows = []
    for candidate in candidates:
        row = dict(candidate)
        row["contact_head_m"] = solved["node_head_m"][candidate["contact_node"]]
        row["attachment_head_m"] = solved["node_head_m"][candidate["attachment_node"]]
        row["source_head_excess_m"] = row["contact_head_m"] - row["source_head_m"]
        row["maximum_feed_flow_m3_s"] = max(
            (
                abs(solved["link_flow_m3_s"].get(name, final_plan["settings_m3_s"].get(name, 0.0)))
                for name in row["feed_path_links"]
            ),
            default=0.0,
        )
        if (
            row["maximum_feed_flow_m3_s"] > 2e-8
            or abs(row["contact_head_m"] - row["attachment_head_m"]) > 1e-5
        ):
            raise ReferenceNotApplicable(
                f"{row['source_cv']}: the proposed source feed leg is not stagnant/equal-head."
            )
        if row["source_head_excess_m"] < -1e-5:
            raise ReferenceNotApplicable(
                f"{row['source_cv']}: another source inlet requires inflow."
            )
        row["at_source_head"] = abs(row["source_head_excess_m"]) <= 1e-5
        row["validated_cv_status"] = "OPEN" if row["at_source_head"] else "CLOSED"
        row["selected_reference"] = row["source_cv"] == chosen["source_cv"]
        rows.append(row)
    if abs(solved["node_head_m"][chosen["contact_node"]] - chosen["source_head_m"]) > 1e-9:
        raise ReferenceNotApplicable("The selected contact did not retain its exact source head.")
    checked["source_equilibrium_validated"] = True
    return final_plan, solved, checked, rows, solves


class IsolatedReferenceSession:
    """Guarded recovery of a pump component with zero fixture withdrawal.

    External cold draw is allowed in source-equilibrium mode. A withdrawal
    inside the component, pump-off request or inadmissible active set returns
    control to a fresh full native project.
    The caller owns physical time; this class never advances it or touches heat.
    """

    def __init__(self, diagnostics, *, reference_mode="zero_demand"):
        if reference_mode not in {"zero_demand", "source_equilibrium"}:
            raise ValueError("Unknown isolated reference mode.")
        self.reference_mode = reference_mode
        self.conducting = deepcopy(diagnostics["failed_iteration_links_not_a_solution"])
        self.reference_heads = {}
        self.reference_contacts = {}
        self.calls = 0
        self.maximum_exchange_m3_s = 0.0
        self.boundary_links = tuple(diagnostics.get("boundary_links", ()))
        self.external_cache = {}

    def solve(
        self, wn, settings, fixture_requests, pump_requests, previous, folder, *,
        time_s, scale, open_ports=None,
    ):
        """Rebuild the current valve plan from live commands at this physical time."""
        loaded_external = any(q != 0 for q in fixture_requests.values())
        if (loaded_external and self.reference_mode != "source_equilibrium") or not any(
            q > 0 for q in pump_requests.values()
        ):
            raise ReferenceNotApplicable(
                "Real demand or pump-off request requires a full-network solve."
            )
        observed = deepcopy(self.conducting)
        for name, q in settings.items():
            observed[name]["conducting"] = q > 0
        for name, q in pump_requests.items():
            observed[name]["conducting"] = q > 0
        failure = dict(
            time_s=time_s,
            requested_fcv_flows_m3_s=settings,
            open_fcvs=sorted(_open_fcv_ids(open_ports or {})),
            boundary_links=list(self.boundary_links),
            fixture_requests_m3_s=fixture_requests,
            pump_requests_m3_s=pump_requests,
            failed_iteration_links_not_a_solution=observed,
            last_converged_state=asdict(previous) if previous is not None else {},
        )
        plans = detect_isolated_plans(
            wn,
            failure,
            active_hypothesis={n for n, q in settings.items() if q > 0},
            assumed_reference_heads=self.reference_heads,
            source_equilibrium=self.reference_mode == "source_equilibrium",
            external_cache=self.external_cache,
        )
        if not plans:
            raise ReferenceNotApplicable("No eligible isolated pumped component remains.")
        heads = dict(previous.node_head_m) if previous else {}
        heads.update({n: float(r.base_head) for n, r in wn.reservoirs()})
        flows = {n: 0.0 for n in wn.link_name_list}
        demands = {n: fixture_requests.get(n, 0.0) for n in wn.node_name_list}
        # An explicitly open port has no active EPANET setting. Its
        # delivered flow is read from the hydraulic solution below.
        fcv_settings = dict(settings)
        for name in failure["open_fcvs"]:
            fcv_settings[name] = 0.0
        opened = {n: bool(observed[n]["conducting"]) for n in wn.link_name_list}
        statuses = {n: "OPEN" if opened[n] else "CLOSED" for n in wn.link_name_list}
        checked, assumed_nodes = [], set()
        pending_reference_heads, pending_contacts = {}, {}
        component_solves = 0
        external_solves = 0
        external_applied = False
        external_warnings = ()
        external_code = 0
        external_diagnostics = []
        external_validated_nodes = set()
        for index, plan in enumerate(plans):
            external = plan.get("external_state")
            if external and not external_applied:
                heads.update(external["node_head_m"])
                # Include the actual negative demand at each supplying reservoir.
                demands.update(external["node_demand_m3_s"])
                fcv_settings.update(external["fcv_setting_m3_s"])
                external_code = external["native_code"]
                flows.update(external["link_flow_m3_s"])
                opened.update(external["link_open"])
                statuses.update(external["link_status"])
                external_solves = external["native_solves"]
                external_applied = True
                external_warnings = external.get("warnings", ())
                external_diagnostics = external.get("diagnostics", [])
                external_validated_nodes.update(external["node_head_m"])
            contact_rows = []
            if self.reference_mode == "source_equilibrium":
                key = tuple(plan["running_pumps"])
                plan, solved, assessment, contact_rows, count = solve_source_equilibrium(
                    wn,
                    plan,
                    Path(folder) / f"component_{index + 1}",
                    preferred_contact=self.reference_contacts.get(key),
                    scale=scale,
                )
                selected = solved["anchor_head_m"]
                component_solves += count
                pending_contacts[key] = plan["anchor"]
            else:
                solved = solve_component(
                    wn, plan, Path(folder) / f"component_{index + 1}", scale=scale
                )
                selected, _ = choose_reference_head(wn, plan, solved)
                component_solves += 1
            # Exact uniform gauge translation; it cannot change a flow or loss.
            # Relative heads retain the live native precision, and actual
            # numerical reference exchange remains measured, never set to zero.
            solved["anchor_head_m"] = selected
            solved["head_coordinate_origin_m"] = selected
            solved["node_head_m"] = {
                n: h + selected for n, h in solved["node_relative_head_m"].items()
            }
            assessment = assess_component(wn, plan, solved)
            if assessment["status"] != "PASS_ISOLATED_EQUATIONS":
                raise ReferenceNotApplicable(
                    "Isolated active set rejected: " + "; ".join(assessment["issues"])
                )
            heads.update(plan["external_heads_m"])
            heads.update(solved["node_head_m"])
            flows.update(solved["link_flow_m3_s"])
            opened.update(solved["link_open"])
            for name in plan["active_fcvs"]:
                flows[name] = settings[name]
                statuses[name] = "ACTIVE"
                opened[name] = True
            for contact in contact_rows:
                name = contact["source_cv"]
                statuses[name] = contact["validated_cv_status"]
                opened[name] = statuses[name] == "OPEN"
            assumed_nodes.update(plan["nodes"])
            pending_reference_heads[plan["anchor"]] = selected
            checked.append(
                dict(
                    anchor=plan["anchor"],
                    head_m=selected,
                    basis=plan["reference_basis"],
                    node_count=len(plan["nodes"]),
                    reference_exchange_m3_s=assessment["reference_exchange_Lmin"] / 60000,
                    raw_reference_exchange_Lmin=assessment["raw_reference_exchange_Lmin"],
                    imposed_anchor_port_balance_Lmin=assessment["imposed_anchor_port_balance_Lmin"],
                    maximum_continuity_error_Lmin=assessment["maximum_continuity_error_Lmin"],
                    closed_cv_checks=assessment["closed_cv_checks"],
                    active_fcv_checks=assessment["active_fcv_checks"],
                    source_contacts=contact_rows,
                )
            )
        idle_initializations = []
        for group in _components(
            wn,
            {n: bool(v["conducting"]) for n, v in observed.items()},
            {n for n, q in settings.items() if q > 0} - set(failure["open_fcvs"]),
        ):
            if (
                group & assumed_nodes
                or group & set(wn.reservoir_name_list)
                or group <= external_validated_nodes
            ):
                continue
            # Completely idle passive islands have zero flow and uniform head.
            # Hold their previous level when available. At startup an island
            # behind closed zero-request FCVs has no prior pressure: choose
            # the common actual source head as an explicitly ASSUMED gauge.
            # It supplies no water, cannot satisfy a real withdrawal, and must
            # still pass every original continuity / closed-CV check below.
            if (
                any(fixture_requests.get(n, 0.0) != 0 for n in group)
                or any(
                    q > 0
                    and (
                        wn.get_link(n).start_node_name in group
                        or wn.get_link(n).end_node_name in group
                    )
                    for n, q in settings.items()
                )
                or any(
                    q > 0
                    and (
                        wn.get_link(n).start_node_name in group
                        or wn.get_link(n).end_node_name in group
                    )
                    for n, q in pump_requests.items()
                )
            ):
                raise ReferenceNotApplicable(
                    "A non-idle outside component needs its own hydraulic solution."
                )
            known = [heads[n] for n in sorted(group) if n in heads and math.isfinite(heads[n])]
            if known:
                level = known[0]
            else:
                sources = [float(r.base_head) for _, r in wn.reservoirs()]
                if (
                    self.reference_mode != "source_equilibrium"
                    or not sources
                    or max(sources) - min(sources) > 1e-10
                ):
                    raise ReferenceNotApplicable(
                        "No established initial head for an idle passive island."
                    )
                level = sources[0]
                idle_initializations.append(
                    dict(
                        nodes=sorted(group),
                        head_m=level,
                        basis="Assumed initial gauge for a closed zero-demand passive island; no source exchange.",
                    )
                )
            heads.update({n: level for n in group})
            assumed_nodes.update(group)
        if set(heads) != set(wn.node_name_list) or not all(
            math.isfinite(x) for x in heads.values()
        ):
            raise ReferenceNotApplicable(
                "Complete finite head metadata is unavailable outside the isolated component."
            )
        for name, link in wn.pipes():
            if (
                link.check_valve
                and not opened[name]
                and heads[link.start_node_name] - heads[link.end_node_name] > 1e-5
            ):
                raise ReferenceNotApplicable(
                    f"{name}: full-network closed-CV inequality is inconsistent."
                )
        for name, requested in pump_requests.items():
            if abs(flows[name] - requested) > 2e-8 + 1e-3 * abs(requested):
                raise ReferenceNotApplicable(
                    f"{name}: isolated solve did not meet the requested circulation flow."
                )
        # Verify original continuity, including the reference and external nodes.
        for name in wn.junction_name_list:
            residual = fixture_requests.get(name, 0.0)
            for link_name in wn.get_links_for_node(name):
                link = wn.get_link(link_name)
                residual += flows[link_name] if link.start_node_name == name else -flows[link_name]
            if abs(residual) > 2e-8:
                raise ReferenceNotApplicable(
                    f"{name}: original full-network continuity was not preserved."
                )
        velocities = {}
        for name, link in wn.links():
            velocities[name] = (
                abs(flows[name]) / (math.pi * link.diameter**2 / 4)
                if link.link_type in {"Pipe", "Valve"}
                else 0.0
            )
        self.calls += 1
        self.reference_heads = pending_reference_heads
        self.reference_contacts = pending_contacts
        largest = max(abs(row["reference_exchange_m3_s"]) for row in checked)
        self.maximum_exchange_m3_s = max(self.maximum_exchange_m3_s, largest)
        return dict(
            node_head_m=heads,
            node_pressure_m={n: heads[n] - wn.get_node(n).elevation for n in wn.junction_name_list}
            | {n: 0.0 for n in wn.reservoir_name_list},
            node_demand_m3_s=demands,
            fcv_setting_m3_s=fcv_settings,
            link_flow_m3_s=flows,
            link_velocity_m_s=velocities,
            link_open=opened,
            link_status=statuses,
            pressure_reference=dict(
                mode=(
                    (
                        "source_equilibrium_external_demands"
                        if loaded_external
                        else "source_equilibrium_zero_demand"
                    )
                    if self.reference_mode == "source_equilibrium"
                    else "isolated_zero_demand"
                ),
                absolute_pressure_validated=False,
                implementation=(
                    SOURCE_EQUILIBRIUM_IMPLEMENTATION
                    if self.reference_mode == "source_equilibrium"
                    else "centred_live_v2"
                ),
                source_equilibrium_validated=self.reference_mode == "source_equilibrium",
                component_native_solves=component_solves + external_solves,
                external_native_solves=external_solves,
                external_native_code=external_code,
                external_native_warnings=list(external_warnings),
                open_fcvs=failure["open_fcvs"],
                external_hydraulic_diagnostics=list(external_diagnostics),
                external_fixture_flow_Lmin=sum(fixture_requests.values()) * 60000,
                idle_passive_pressure_initializations=idle_initializations,
                assumed_nodes=sorted(assumed_nodes),
                components=checked,
                maximum_exchange_m3_s=largest,
                native_status_inferred_for_active_set=True,
            ),
        )
