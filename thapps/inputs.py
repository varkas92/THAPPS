"""
Prepare network, flow and material data for a coupled THAPPS simulation.

The network workbook defines link properties, flow requests and the supply
hierarchy of thermostatic mixing valves (TMVs). A separate workbook provides
temperature-dependent material properties. The readers convert lengths to
metres and flow rates to m³/s. Temperatures remain in °C and times in seconds.

Use ``thapps.coupled.load_model`` to read the EPANET network and both workbooks
together. This module also provides helpers for sampling schedules, assigning
initial temperatures, describing heater geometry and inferring pipe roles
from the network and declared water uses.
"""

from __future__ import annotations

import math
import re
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from functools import lru_cache
from math import isfinite, pi, sqrt
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

if TYPE_CHECKING:
    from wntr.network import WaterNetworkModel
    from wntr.network.elements import Pipe

    from .temperature import SimulationContext

# ==========================================================================
# Workbook fields and shared parsing rules
# ==========================================================================

PIPE_COLUMNS = [
    "ID",
    "room_T_C",
    "initial_T_C",
    "pipe_material",
    "e_pipe_m",
    "k_insulator_W_mK",
    "e_insulator_m",
    "k_wall_W_mK",
    "z_wall_m",
    "element_type",
    "heater_T_C",
    "source_T_C",
    "insulation_product",
    "notes",
]
VALVE_COLUMNS = ["TMV", "target_T_C", "supplies", "mode"]
PIPE_HEADERS = [
    "ID",
    "room_T (°C)",
    "initial_T (°C)",
    "pipe_material",
    "e_pipe (mm)",
    "k_insulator (W/(m*K))",
    "e_insulator (mm)",
    "k_wall (W/(m*K))",
    "z_wall (mm)",
    "element_type",
    "heater_T (°C)",
    "source_T (°C)",
    "insulation_product",
    "notes",
]
VALVE_HEADERS = ["TMV", "target_T (°C)", "supplies", "mode"]
PATTERN_TIME_HEADER = "Time (s), flows in L/min"


@dataclass
class NetworkInputs:
    """
    Store the three network tables and the order of mixer evaluation.

    Attributes
    ----------
    pipes : pandas.DataFrame
        One row per INP pipe link, indexed by ID. The column names include the
        units of the thermal and geometric properties.
    patterns : pandas.DataFrame
        Demand and pump requests [m³/s] indexed by elapsed time [s].
    valves : pandas.DataFrame
        One row per mixer with its target [°C], mode and immediate supply list.
    tmv_order : tuple of str
        Mixer IDs in downstream-to-upstream order. Each child is evaluated
        before its parent so the parent can include the child's flow request.
    """

    pipes: pd.DataFrame
    patterns: pd.DataFrame
    valves: pd.DataFrame
    tmv_order: tuple[str, ...]


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or bool(pd.isna(value))


def _number(
    value: object, where: str, *, optional: bool = False, minimum: float | None = None
) -> float | None:
    """Read one finite value, distinguishing optional blanks from explicit zeros."""
    if _blank(value):
        if optional:
            return None
        raise ValueError(
            f"{where}: a numeric value is required; use explicit zero where appropriate."
        )
    if isinstance(value, (bool, np.bool_)):
        raise ValueError(f"{where}: a number is required, not a Boolean.")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{where}: expected a number, received {value!r}.") from exc
    if not np.isfinite(number) or (minimum is not None and number < minimum):
        raise ValueError(
            f"{where}: expected a finite value"
            + (f" >= {minimum}." if minimum is not None else ".")
        )
    return number


def _identifier(value: object, where: str) -> str:
    """Preserve text IDs and remove the decimal suffix from integral Excel numbers."""
    if _blank(value):
        raise ValueError(f"{where}: an ID is required.")
    if isinstance(value, (float, np.floating)) and float(value).is_integer():
        value = int(value)
    name = str(value).strip()
    if any(c.isspace() for c in name) or ";" in name:
        raise ValueError(f"{where}: IDs must not contain whitespace or semicolons.")
    return name


def _key(value: object) -> str:
    """Normalise a column label for matching while leaving element IDs unchanged."""
    return re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")


def _workbook_sheets(
    path: str | Path, names: tuple[str, ...] | None = None
) -> dict[str, pd.DataFrame]:
    """Keep literal IDs, blank cells and spreadsheet errors distinct during import."""
    sheets = {}
    if Path(path).suffix.lower() not in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        # Other workbook formats use the corresponding optional pandas engine.
        frames = pd.read_excel(
            path, sheet_name=None, header=None, dtype=object, keep_default_na=False
        )
        for name, frame in frames.items():
            if names is not None and name not in names:
                continue
            errors = np.argwhere(frame.isna().to_numpy())
            if len(errors):
                row, column = errors[0]
                address = f"{get_column_letter(int(column) + 1)}{row + 1}"
                raise ValueError(f"{name}!{address} contains a spreadsheet error.")
            sheets[name] = frame.mask(frame.eq(""), None)
        return sheets

    with ExitStack() as files:
        book = files.enter_context(closing(load_workbook(path, read_only=True)))
        cached = None
        for sheet in book.worksheets:
            if names is not None and sheet.title not in names:
                continue
            # The model reads saved results. Excel evaluates the formulas.
            # Open the value view only for workbooks that contain formulas.
            # Some workbook writers leave inaccurate dimensions in the sheet metadata.
            sheet.reset_dimensions()
            rows = []
            for row in sheet.iter_rows():
                values = []
                for cell in row:
                    if cell.data_type == "f":
                        if cached is None:
                            cached = files.enter_context(closing(load_workbook(path, data_only=True)))
                        cell = cached[sheet.title][cell.coordinate]
                        if cell.value is None:
                            raise ValueError(
                                f"{sheet.title}!{cell.coordinate} has no saved formula result. "
                                "Recalculate and save the workbook or enter a value."
                            )
                    if cell.data_type == "e":
                        raise ValueError(
                            f"{sheet.title}!{cell.coordinate} contains the Excel error {cell.value}."
                        )
                    values.append(cell.value)
                rows.append(values)
            sheets[sheet.title] = pd.DataFrame(rows, dtype=object)
    return sheets


def _table(raw: pd.DataFrame, sheet: str) -> pd.DataFrame:
    """Check the original header row before pandas can rename duplicate columns."""
    raw = raw.dropna(axis=0, how="all").dropna(axis=1, how="all")
    if raw.empty:
        raise ValueError(f"{sheet}: the header row is missing.")
    headers = list(raw.iloc[0])
    if any(_blank(h) for h in headers):
        raise ValueError(f"{sheet}: populated columns need headers.")
    if len({str(h).strip() for h in headers}) != len(headers):
        raise ValueError(f"{sheet}: duplicate column headers.")
    # Keep Excel row numbers in diagnostics even when a user leaves rows empty.
    frame = raw.iloc[1:].copy()
    frame.columns = headers
    frame.index = frame.index + 1
    return frame

# ==========================================================================
# Pipe properties and thermal boundaries
# ==========================================================================


def _pipe_column(header: object) -> str:
    """Map a workbook header to the internal field used after unit conversion."""
    key = _key(header)
    direct = {
        "id": "ID",
        "room_t_c": "room_T_C",
        "initial_t_c": "initial_T_C",
        "e_pipe_mm": "e_pipe_m",
        "k_insulator_w_m_k": "k_insulator_W_mK",
        "e_insulator_mm": "e_insulator_m",
        "k_wall_w_m_k": "k_wall_W_mK",
        "z_wall_mm": "z_wall_m",
        "element_type": "element_type",
        "heater_t_c": "heater_T_C",
        "source_t_c": "source_T_C",
        "insulation_product": "insulation_product",
        "notes": "notes",
    }
    if key.startswith("pipe_material"):
        return "pipe_material"
    if key.startswith("blank_none_"):
        key = key[len("blank_none_") :]
    if key not in direct:
        raise ValueError(f"Pipes: unsupported header {header!r}. Length headers must specify mm.")
    return direct[key]


def _read_pipes(raw: pd.DataFrame) -> pd.DataFrame:
    """Read pipe layers, convert thicknesses from mm to m and check prescribed temperatures."""
    frame = _table(raw, "Pipes")
    columns = [_pipe_column(h) for h in frame.columns]
    if len(set(columns)) != len(columns):
        raise ValueError("Pipes: columns map to duplicate fields.")
    frame.columns = columns
    required = PIPE_COLUMNS[:9]
    missing = set(required) - set(columns)
    if missing:
        raise ValueError(f"Pipes: missing columns {sorted(missing)}.")
    rows = []
    for position, row in frame.iterrows():
        where = f"Pipes row {position}"
        name = _identifier(row["ID"], where)
        kind_value = row.get("element_type")
        kind = "pipe" if _blank(kind_value) else str(kind_value).strip().lower()
        if kind not in {"pipe", "heater", "boundary", "excluded"}:
            raise ValueError(
                f"{where} ({name}): element_type must be pipe, heater, boundary or excluded."
            )
        excluded = kind in {"boundary", "excluded"}
        material = row["pipe_material"]
        if _blank(material):
            raise ValueError(f"{where} ({name}): pipe_material is required.")
        # In Python, True and False also compare equal to material codes 1 and 0.
        if isinstance(material, (bool, np.bool_)):
            raise ValueError(f"{where} ({name}): pipe_material needs a material name or code.")
        if isinstance(material, str):
            material = material.strip().lower()
        material = {0: "cu", 1: "pex", "0": "cu", "1": "pex", "copper": "cu"}.get(
            material, str(material)
        )
        record = dict(ID=name, element_type=kind, pipe_material=material)
        for field in ("room_T_C", "initial_T_C"):
            record[field] = _number(row[field], f"{where} {field}", optional=excluded)
        # Convert all layer dimensions from the workbook's millimetres to metres here.
        for field in ("e_pipe_m", "e_insulator_m", "z_wall_m"):
            value = _number(
                row[field],
                f"{where} {field}",
                optional=(field != "e_pipe_m" or excluded),
                minimum=0,
            )
            record[field] = (value or 0) / 1000
        for field in ("k_insulator_W_mK", "k_wall_W_mK"):
            record[field] = _number(row[field], f"{where} {field}", optional=True, minimum=0) or 0
        if kind == "pipe" and record["e_pipe_m"] <= 0:
            raise ValueError(f"{where} ({name}): ordinary pipes need positive wall thickness.")
        for thickness, conductivity in [
            ("e_insulator_m", "k_insulator_W_mK"),
            ("z_wall_m", "k_wall_W_mK"),
        ]:
            if record[thickness] > 0 and record[conductivity] <= 0:
                raise ValueError(
                    f"{where} ({name}): positive {thickness} needs positive {conductivity}."
                )
        for field in ("heater_T_C", "source_T_C"):
            record[field] = _number(row.get(field), f"{where} {field}", optional=True)
        if kind == "heater" and record["heater_T_C"] is None:
            raise ValueError(f"{where} ({name}): a heater_T value is required.")
        if kind == "boundary" and record["source_T_C"] is None:
            raise ValueError(f"{where} ({name}): a source_T value is required.")
        for field in ("insulation_product", "notes"):
            value = row.get(field)
            record[field] = "" if _blank(value) else str(value).strip()
        rows.append(record)
    if not rows:
        raise ValueError("Pipes: at least one pipe record is required.")
    result = pd.DataFrame(rows, columns=PIPE_COLUMNS)
    if result["ID"].duplicated().any():
        raise ValueError("Pipes: duplicate pipe IDs.")
    return result.set_index("ID", drop=False)

# ==========================================================================
# Flow requests and mixer supply hierarchy
# ==========================================================================


def _read_patterns(raw: pd.DataFrame) -> pd.DataFrame:
    """Read flow requests [L/min] as a time-indexed table [m³/s]."""
    frame = _table(raw, "Patterns")
    header = str(frame.columns[0])
    if _key(header) != _key(PATTERN_TIME_HEADER):
        raise ValueError(f"Patterns: first header must be {PATTERN_TIME_HEADER!r}.")
    if frame.empty or len(frame.columns) < 2:
        raise ValueError("Patterns: at least one timestamp and one flow column are required.")
    names = [_identifier(h, "Patterns header") for h in frame.columns[1:]]
    if len(set(names)) != len(names):
        raise ValueError("Patterns: duplicate flow IDs.")
    times = [
        _number(v, f"Patterns row {i}, time", minimum=0)
        for i, v in frame.iloc[:, 0].items()
    ]
    if times[0] != 0 or np.any(np.diff(times) <= 0):
        raise ValueError("Patterns: timestamps must start at zero and increase strictly.")
    # Demand points and pumps use the same conversion from L/min to m³/s.
    values = [
        [
            _number(v, f"Patterns row {i}, {name}", minimum=0) / 60000
            for name, v in zip(names, row)
        ]
        for i, row in zip(frame.index, frame.iloc[:, 1:].to_numpy())
    ]
    return pd.DataFrame(values, index=pd.Index(times, name="time_s"), columns=names)


def _read_valves(raw: pd.DataFrame) -> pd.DataFrame:
    """Read each mixer and its immediate downstream users. A header alone is valid."""
    frame = _table(raw, "Valves")
    mapping = {
        "tmv": "TMV",
        "target_t_c": "target_T_C",
        "supplies": "supplies",
        "mode": "mode",
    }
    try:
        frame.columns = [mapping[_key(h)] for h in frame.columns]
    except KeyError as exc:
        raise ValueError("Valves: use TMV, target_T (°C), supplies and mode headers.") from exc
    if len(frame.columns) != len(VALVE_COLUMNS) or set(frame.columns) != set(VALVE_COLUMNS):
        raise ValueError("Valves: use TMV, target_T (°C), supplies and mode headers.")
    rows = []
    for position, row in frame.iterrows():
        where = f"Valves row {position}"
        name = _identifier(row["TMV"], where)
        mode = str(row["mode"]).strip().lower()
        if mode not in {"automatic", "full_hot", "full_cold"}:
            raise ValueError(f"{where} ({name}): unsupported mode {mode!r}.")
        target = _number(row["target_T_C"], f"{where} target_T", optional=(mode != "automatic"))
        if _blank(row["supplies"]):
            raise ValueError(f"{where} ({name}): supplies must list immediate downstream users.")
        supplies = tuple(
            _identifier(s, f"{where} supplies") for s in str(row["supplies"]).split(";")
        )
        if len(supplies) != len(set(supplies)):
            raise ValueError(f"{where} ({name}): duplicate supplies entries.")
        rows.append(dict(TMV=name, target_T_C=target, supplies=supplies, mode=mode))
    result = pd.DataFrame(rows, columns=VALVE_COLUMNS).set_index("TMV", drop=False)
    if result.index.duplicated().any():
        raise ValueError("Valves: duplicate TMV IDs.")
    return result


def _hierarchy_order(valves: pd.DataFrame, patterns: pd.DataFrame) -> tuple[str, ...]:
    """Check the declared supply relationships and order mixers from children to parents."""
    known = set(valves.index) | set(patterns.columns)
    if set(valves.index) & set(patterns.columns):
        raise ValueError("TMV IDs and pattern IDs must be distinct.")
    parent_of = {}
    for name, row in valves.iterrows():
        for child in row["supplies"]:
            if child not in known:
                raise ValueError(f"Valves ({name}): unknown supplies ID {child!r}.")
            if child in parent_of:
                raise ValueError(f"Valves: {child!r} is listed under multiple parents.")
            parent_of[child] = name
    visited, active, order = set(), set(), []

    def visit(name):
        if name in active:
            raise ValueError(f"Valves: circular TMV dependency involving {name!r}.")
        if name in visited:
            return
        active.add(name)
        for child in valves.loc[name, "supplies"]:
            if child in valves.index:
                visit(child)
        active.remove(name)
        visited.add(name)
        order.append(name)

    for name in valves.index:
        visit(name)
    return tuple(order)

# ==========================================================================
# Workbook readers
# ==========================================================================


def load_network_properties(path: str | Path) -> NetworkInputs:
    """
    Read the network workbook and check the declared mixer hierarchy.

    Parameters
    ----------
    path : str or pathlib.Path
        Workbook containing ``Pipes``, ``Patterns`` and ``Valves``. For a network
        without mixers, keep the column headers in ``Valves`` and leave it empty.

    Returns
    -------
    NetworkInputs
        Link properties, requested flows, mixer settings and evaluation order.

    Notes
    -----
    The workbook lists the immediate users supplied by each mixer. The network
    ID checks take place in ``validate_network_ids`` once the INP is available.
    The controller in ``thapps.tmv`` calculates the inlet split during a run.
    """
    required = ("Pipes", "Patterns", "Valves")
    sheets = _workbook_sheets(path, required)
    missing = set(required) - set(sheets)
    if missing:
        raise ValueError(f"Workbook missing sheets {sorted(missing)}.")
    pipes = _read_pipes(sheets["Pipes"])
    patterns = _read_patterns(sheets["Patterns"])
    valves = _read_valves(sheets["Valves"])
    return NetworkInputs(pipes, patterns, valves, _hierarchy_order(valves, patterns))


def load_physical_property_tables(path: str | Path) -> dict[str, pd.DataFrame]:
    """
    Read temperature-dependent properties from the physical-properties workbook.

    Parameters
    ----------
    path : str or pathlib.Path
        Workbook with one sheet per property. Each table needs two column
        headers and at least two rows of increasing temperature [°C] and finite
        property values in the units used by the thermal model.

    Returns
    -------
    dict of str to pandas.DataFrame
        Sheet names mapped to tables with columns ``temperature_C`` and ``value``.
        The reader takes the first two populated columns of each sheet.
    """
    sheets = _workbook_sheets(path)
    result = {}
    for name, raw in sheets.items():
        # Retain a labelled but empty property column so it cannot be silently
        # replaced by numbers from an adjacent notes column.
        raw = raw.dropna(how="all").dropna(axis=1, how="all")
        # A missing header would discard the first measurement and move the
        # lower limit of the interpolation table to the second temperature.
        if raw.empty or raw.shape[1] < 2:
            raise ValueError(f"Physical properties ({name}): two column headers are required.")
        labels = raw.iloc[0, :2]
        if any(_blank(v) for v in labels) or pd.to_numeric(labels, errors="coerce").notna().all():
            raise ValueError(f"Physical properties ({name}): check the two column headers.")
        frame = raw.iloc[1:]
        if len(frame) < 2:
            raise ValueError(
                f"Physical properties ({name}): at least two temperature/value rows are required."
            )
        pair = frame.iloc[:, :2]
        # Numeric conversion alone would accept Excel TRUE and FALSE as 1 and 0.
        values = pair.apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float)
        for col, column in enumerate(pair.columns):
            for row, (index, value) in enumerate(pair[column].items()):
                if isinstance(value, (bool, np.bool_)) or not np.isfinite(values[row, col]):
                    address = f"{get_column_letter(int(column) + 1)}{index + 1}"
                    raise ValueError(f"{name}!{address} requires a finite number.")
        if np.any(np.diff(values[:, 0]) <= 0):
            raise ValueError(
                f"Physical properties ({name}): strictly increasing temperatures are required."
            )
        result[name] = pd.DataFrame(values, columns=["temperature_C", "value"])
    if not result:
        raise ValueError("The physical-properties workbook is empty.")
    return result

# ==========================================================================
# Temperature-dependent property lookup
# ==========================================================================


class _PropertyInterpolator:
    """
    Interpolate one property and cache repeated scalar queries.

    The heat-transfer calculation often revisits the same temperature across
    many pipe elements. Cache exact scalar temperatures to preserve the table
    resolution. Evaluate arrays directly and preserve their shape.
    """

    def __init__(self, table: pd.DataFrame) -> None:
        self.x = table.iloc[:, 0].to_numpy(dtype=float, copy=True)
        self.y = table.iloc[:, 1].to_numpy(dtype=float, copy=True)
        self.x.flags.writeable = self.y.flags.writeable = False
        self.constant = float(self.y[0]) if np.all(self.y == self.y[0]) else None
        self.scalar = lru_cache(maxsize=4096)(self._scalar)

    def _scalar(self, temperature: float) -> float:
        if self.constant is not None:
            return float("nan") if math.isnan(temperature) else self.constant
        return float(np.interp(temperature, self.x, self.y))

    def __call__(self, temperature: float | np.ndarray) -> float | np.ndarray:
        if isinstance(temperature, (float, int, np.floating, np.integer)):
            return self.scalar(float(temperature))
        return np.interp(temperature, self.x, self.y)


def build_interpolators(tables: dict[str, pd.DataFrame]) -> dict:
    """
    Build one linear interpolation function for each property.

    Parameters
    ----------
    tables : dict of str to pandas.DataFrame
        Tables returned by ``load_physical_property_tables``.

    Returns
    -------
    dict
        Functions keyed by sheet name. Each accepts a temperature [°C] or
        array of temperatures and returns values in the units of the table.
        Outside the tabulated range the nearest endpoint value is used.
    """
    return {name: _PropertyInterpolator(table) for name, table in tables.items()}

# ==========================================================================
# Workbook and EPANET network consistency
# ==========================================================================


def _warn_valve_positions(wn: WaterNetworkModel) -> None:
    """Flag drawn spans that have no physical pipe volume in the thermal model."""
    separated = []
    # A pipe with a check valve retains its length and is not a valve link.
    for name in wn.valve_name_list:
        valve = wn.get_link(name)
        start, end = valve.start_node, valve.end_node
        a, b = start.coordinates, end.coordinates
        pairs = list(zip(a[:2], b[:2])) if a is not None and b is not None else []
        pairs.append((getattr(start, "elevation", None), getattr(end, "elevation", None)))
        if any(
            not math.isclose(x, y, rel_tol=0.0, abs_tol=1e-9)
            for x, y in pairs if x is not None and y is not None
        ):
            separated.append(f"{name} ({start.name} to {end.name})")
    if separated:
        warnings.warn(
            "Valve endpoints differ in plan or elevation for " + ", ".join(separated)
            + ". Valves have no thermal length or storage. If the separation represents "
            "real pipework, include a physical pipe. Hydraulic settings are unchanged.",
            UserWarning,
        )


def validate_network_ids(inputs: NetworkInputs, wn: WaterNetworkModel) -> None:
    """
    Match workbook records and mixer connections to an EPANET network.

    Parameters
    ----------
    inputs : NetworkInputs
        Parsed network workbook.
    wn : wntr.network.WaterNetworkModel
        Network loaded from the corresponding INP file.

    Raises
    ------
    ValueError
        If the pipe IDs differ, a flow column fails to identify exactly one
        junction or pump, or a mixer or its paired flow-control valves cannot
        be matched.

    Warns
    -----
    UserWarning
        If valve endpoints differ in plan or elevation beyond round-off.

    Notes
    -----
    Each hot and cold port must lead to the named mixer directly or through
    unbranched pipe sections. The workbook defines which users the mixer
    supplies. Check those assignments against the intended downstream paths
    when adapting a network. These checks leave the network and controls unchanged.
    """
    pipe_ids = set(wn.pipe_name_list)
    if set(inputs.pipes.index) != pipe_ids:
        raise ValueError(
            f"Pipes/INP IDs differ: missing={sorted(pipe_ids - set(inputs.pipes.index))}, extra={sorted(set(inputs.pipes.index) - pipe_ids)}."
        )
    # EPANET permits a node and a link to have the same ID. One workbook
    # column must identify only one flow request.
    junctions = set(wn.junction_name_list)
    pumps = set(wn.pump_name_list)
    columns = set(inputs.patterns.columns)
    ambiguous = columns & junctions & pumps
    if ambiguous:
        raise ValueError(f"Patterns: IDs match both a junction and a pump: {sorted(ambiguous)}.")
    unknown = columns - (junctions | pumps)
    if unknown:
        raise ValueError(f"Patterns: IDs are neither junctions nor pumps: {sorted(unknown)}.")
    for name in inputs.valves.index:
        if name not in wn.node_name_list:
            raise ValueError(f"Valves: missing mixer node {name!r}.")
        for prefix in ("VH_", "VC_"):
            valve_id = prefix + name
            if valve_id not in wn.valve_name_list:
                raise ValueError(f"Valves: missing FCV {valve_id!r}.")
            valve = wn.get_link(valve_id)
            if valve.valve_type != "FCV":
                raise ValueError(f"Valves: {valve_id} must be an FCV.")
            # A short pipe can separate the control valve from the mixing node.
            # A branch along this path would make the port assignment ambiguous.
            node, previous, visited = valve.end_node_name, valve_id, set()
            while node != name:
                if node in visited:
                    raise ValueError(f"Valves: {valve_id} outlet path contains a loop.")
                visited.add(node)
                following = [n for n in wn.get_links_for_node(node) if n != previous]
                if len(following) != 1:
                    raise ValueError(
                        f"Valves: {valve_id} must reach {name} directly or through unbranched pipe stubs."
                    )
                link = wn.get_link(following[0])
                if link.link_type != "Pipe":
                    raise ValueError(f"Valves: {valve_id} has a non-pipe element before {name}.")
                node = link.end_node_name if link.start_node_name == node else link.start_node_name
                previous = link.name
    referenced = {prefix + name for name in inputs.valves.index for prefix in ("VH_", "VC_")}
    unlisted = {name for name in wn.valve_name_list if name.startswith(("VH_", "VC_"))} - referenced
    if unlisted:
        raise ValueError(f"Valves: model TMV ports omitted from workbook: {sorted(unlisted)}.")
    _warn_valve_positions(wn)


# ==========================================================================
# Demand pattern sampling
# ==========================================================================


@dataclass(frozen=True)
class PatternSchedule:
    """
    Store sampled requests and their source timestamps.

    Attributes
    ----------
    flows : pandas.DataFrame
        Requested flows [m³/s] indexed by stored model times [s].
    source_times_s : pandas.Series
        Workbook timestamp [s] selected at each stored model time.
    time_step_s : int
        Requested sampling interval [s]. Compact storage can span several
        intervals between rows.
    duration_s : int
        Exact end time of the schedule [s].
    notes : tuple of str
        Messages about timestamp spacing and the final interval.
    """

    flows: pd.DataFrame
    source_times_s: pd.Series
    time_step_s: int
    duration_s: int
    notes: tuple[str, ...]

    @property
    def step_durations_s(self) -> np.ndarray:
        """Return intervals between stored rows [s], including any short final interval."""
        return np.diff(self.flows.index.to_numpy(dtype=float))


def _seconds(value: object, name: str, *, allow_zero: bool = False) -> int:
    message = (
        f"{name} must be a {'nonnegative' if allow_zero else 'positive'} integer number of seconds."
    )
    if isinstance(value, (bool, np.bool_)):
        raise ValueError(message)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(message) from exc
    if not np.isfinite(number) or not number.is_integer() or number < (0 if allow_zero else 1):
        raise ValueError(message)
    return int(number)


def sample_patterns(
    patterns: pd.DataFrame,
    time_step_s: int,
    duration_s: int,
    *,
    note: Callable[[str], object] | None = print,
    compact: bool = False,
) -> PatternSchedule:
    """
    Sample the requested flows using the latest available workbook row.

    Parameters
    ----------
    patterns : pandas.DataFrame
        Requested flows [m³/s] indexed by elapsed time [s], starting at zero.
    time_step_s : int
        Positive sampling interval [s].
    duration_s : int
        End time [s]. Zero returns a single snapshot.
    note : callable or None, optional
        Receives each timing note. The default prints it. Pass ``None`` for
        silent operation. The schedule retains all notes in either case.
    compact : bool, optional
        Store only the start, end and first sampling time at or after each
        workbook timestamp within the requested duration.

    Returns
    -------
    PatternSchedule
        Sampled flows and source times, including the exact end time even
        when the final interval is shorter than the sampling interval.

    Notes
    -----
    Each row applies until the next timestamp. The last value persists to
    the end of the simulation. There is no automatic repetition or interpolation.
    A draw that starts and ends between consecutive sample times can be missed.
    Compact storage uses the same sampling rule as the full schedule.
    """
    time_step_s = _seconds(time_step_s, "time_step_s")
    duration_s = _seconds(duration_s, "duration_s", allow_zero=True)
    if not isinstance(patterns, pd.DataFrame) or patterns.empty:
        raise ValueError("Patterns must be a nonempty time-indexed DataFrame.")
    if patterns.columns.has_duplicates or patterns.index.has_duplicates:
        raise ValueError("Patterns need unique flow IDs and timestamps.")
    try:
        times = patterns.index.to_numpy(dtype=float)
        values = patterns.to_numpy(dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("Pattern timestamps and SI flows must be numeric.") from exc
    if not np.isfinite(times).all() or times[0] != 0 or np.any(np.diff(times) <= 0):
        raise ValueError("Pattern timestamps must start at zero and increase strictly.")
    if not np.isfinite(values).all() or np.any(values < 0):
        raise ValueError("Pattern SI flows must be finite and nonnegative.")

    if compact:
        # Round up so that a hydraulic substep cannot activate a draw before
        # the first sampling time at which the draw would appear.
        snapped = np.ceil(times / time_step_s) * time_step_s
        model_times = np.unique(np.r_[0, snapped[snapped <= duration_s], duration_s]).astype(
            np.int64
        )
    else:
        model_times = np.arange(0, duration_s, time_step_s, dtype=np.int64)
        model_times = np.append(model_times, duration_s)
    # A request changes at its own timestamp, including at the exact end time.
    row_numbers = np.searchsorted(times, model_times, side="right") - 1
    flows = pd.DataFrame(
        values[row_numbers].copy(),
        index=pd.Index(model_times, name="time_s"),
        columns=patterns.columns.copy(),
    )
    source_times = pd.Series(times[row_numbers], index=flows.index, name="source_time_s")

    notes = []
    spacing = np.diff(times)
    if len(spacing) and not np.allclose(spacing, time_step_s, rtol=0, atol=1e-9):
        if np.allclose(spacing, spacing[0], rtol=0, atol=1e-9):
            description = f"Workbook rows are spaced {spacing[0]:g} s apart"
        else:
            description = "Workbook timestamps are irregular"
        notes.append(
            f"{description}; model timestep is {time_step_s} s. "
            "Each sample uses the latest row at or before its time, without interpolation."
        )
    if duration_s % time_step_s:
        notes.append(
            f"The final interval is {duration_s % time_step_s} s so the schedule ends "
            f"at exactly {duration_s} s."
        )
    if duration_s > times[-1]:
        notes.append(
            f"The final workbook row at {times[-1]:g} s is held through {duration_s} s; "
            "patterns do not repeat automatically."
        )
    for message in notes:
        if note is not None:
            note("NOTE: " + message)
    return PatternSchedule(flows, source_times, time_step_s, duration_s, tuple(notes))


# ==========================================================================
# Optional water and pipe-wall starting temperatures
# ==========================================================================


def apply_initial_temperatures(
    inputs: NetworkInputs, path: str | Path | None = None
) -> NetworkInputs:
    """
    Use workbook temperatures or load a snapshot of water and pipe-wall temperatures.

    Parameters
    ----------
    inputs : NetworkInputs
        Parsed network workbook with initial temperatures [°C].
    path : str or pathlib.Path or None, optional
        CSV with ``ID`` and ``initial_T_C`` for every pipe, heater and boundary.
        A stationary-wall restart can also supply ``initial_pipe_wall_T_C``.
        Prescribed boundary and heater temperatures must match the workbook.
        If supplied, ``element_type`` and ``snapshot_time_s`` are also checked.

    Returns
    -------
    NetworkInputs
        The original object when no path is supplied. Otherwise a new object
        with a copy of the pipe table and the same patterns and valve settings.

    Notes
    -----
    The snapshot provides one bulk temperature per element. A separate pipe
    wall starts at the supplied wall temperature or defaults to the bulk
    temperature when the wall column is absent. A volume-based entrance
    can also retain two section means for water and wall. A snapshot
    carries no parcel history, water age or cumulative indicators.
    """
    if path is None:
        return inputs
    frame = pd.read_csv(path, dtype={"ID": str}, keep_default_na=False)
    if not {"ID", "initial_T_C"} <= set(frame.columns):
        raise ValueError("Initial-temperature CSV requires ID and initial_T_C columns.")
    if frame.ID.str.strip().eq("").any() or frame.ID.duplicated().any():
        raise ValueError("Initial-temperature CSV contains empty or duplicate IDs.")
    physical = inputs.pipes.loc[inputs.pipes.element_type.isin({"pipe", "heater", "boundary"})]
    missing, extra = set(physical.index) - set(frame.ID), set(frame.ID) - set(physical.index)
    if missing or extra:
        raise ValueError(
            f"Initial-temperature CSV coverage mismatch: "
            f"missing {sorted(missing)}, unknown {sorted(extra)}."
        )
    frame = frame.set_index("ID").loc[physical.index]
    # The CSV reader can infer a Boolean column and convert it to 0 or 1.
    for field in ("initial_T_C", "initial_pipe_wall_T_C", "snapshot_time_s"):
        if field in frame and pd.api.types.is_bool_dtype(frame[field]):
            raise ValueError(f"Snapshot field {field} requires numeric values.")
    try:
        temperatures = pd.to_numeric(frame.initial_T_C, errors="raise").astype(float)
    except (TypeError, ValueError) as error:
        raise ValueError("Initial temperatures must be finite numbers in degrees C.") from error
    if not np.isfinite(temperatures.to_numpy()).all():
        raise ValueError("Initial temperatures must be finite numbers in degrees C.")
    if "element_type" in frame and not frame.element_type.eq(physical.element_type).all():
        raise ValueError("Initial-temperature CSV element types do not match the model.")
    if "snapshot_time_s" in frame:
        try:
            times = pd.to_numeric(frame.snapshot_time_s, errors="raise").astype(float)
        except (TypeError, ValueError) as error:
            raise ValueError("Snapshot times must be one finite nonnegative time.") from error
        if not np.isfinite(times).all() or (times < 0).any() or times.nunique() != 1:
            raise ValueError("Snapshot times must be one finite nonnegative time.")
    for kind, field in [("boundary", "source_T_C"), ("heater", "heater_T_C")]:
        names = physical.index[physical.element_type == kind]
        if not np.allclose(
            temperatures.loc[names], physical.loc[names, field].astype(float), atol=1e-8, rtol=0
        ):
            raise ValueError(
                f"Initial-temperature CSV cannot change prescribed {kind} temperatures."
            )
    pipes = inputs.pipes.copy(deep=True)
    pipes["initial_T_C"] = pipes.initial_T_C.astype(float)
    pipes.loc[physical.index, "initial_T_C"] = temperatures
    if "initial_pipe_wall_T_C" in frame:
        values = pd.to_numeric(frame.initial_pipe_wall_T_C, errors="raise").astype(float)
        if not np.isfinite(values).all():
            raise ValueError("Pipe-wall restart temperatures must be finite.")
        pipes.loc[physical.index, "initial_pipe_wall_T_C"] = values
    elif "initial_pipe_wall_T_C" in pipes:
        pipes = pipes.drop(columns="initial_pipe_wall_T_C")
    # A temperature snapshot can retain the two sides of an internal
    # entrance boundary. Old snapshots and ordinary pipe rows need no additions.
    fields = ["initial_entry_fraction", "initial_entry_T_C", "initial_entry_wall_T_C",
              "initial_remainder_T_C", "initial_remainder_wall_T_C"]
    pipes = pipes.drop(columns=fields, errors="ignore")
    if any(key in frame for key in fields):
        if not set(fields) <= set(frame):
            raise ValueError("Incomplete entrance snapshot columns.")
        active = frame[fields].ne("").any(axis=1)
        if active.any():
            rows = frame.loc[active, fields]
            if rows.eq("").any().any() or any(pd.api.types.is_bool_dtype(rows[k]) for k in fields):
                raise ValueError("Incomplete or non-numeric entrance temperatures.")
            values = rows.apply(pd.to_numeric, errors="raise").astype(float)
            if (not np.isfinite(values.to_numpy()).all()
                    or not values.initial_entry_fraction.between(0, 1, inclusive="neither").all()
                    or not physical.loc[values.index, "element_type"].eq("pipe").all()):
                raise ValueError("Invalid entrance fraction or temperatures in snapshot.")
            for key in fields:
                pipes[key] = values[key].reindex(pipes.index)
    return replace(inputs, pipes=pipes)


# ==========================================================================
# Length partitions for network preparation
# ==========================================================================


def mesh_lengths(
    length_m: float, nominal_m: float, *, minimum_m: float | None = None
) -> list[float]:
    """
    Divide one physical pipe span into cell lengths.

    Parameters
    ----------
    length_m : float
        Available length between fixed network features [m].
    nominal_m : float
        Preferred cell length [m].
    minimum_m : float or None, optional
        Smallest admissible cell length [m]. Defaults to the nominal length.

    Returns
    -------
    list of float
        Cell lengths [m] in order. A remainder below the minimum is added
        to the previous cell, which can make the last cell longer than nominal.

    Notes
    -----
    This helper operates on a single span during network preparation.
    A span shorter than the minimum needs an explicit resolution choice.
    Loading an existing INP preserves its discretisation.
    """
    minimum_m = nominal_m if minimum_m is None else minimum_m
    if any(
        isinstance(v, bool) or not math.isfinite(v) or v <= 0
        for v in (length_m, nominal_m, minimum_m)
    ):
        raise ValueError("Mesh lengths must be finite positive numbers.")
    if nominal_m < minimum_m:
        raise ValueError("Nominal mesh length cannot be smaller than the minimum.")
    tol = 1e-9 * max(1.0, length_m)
    if length_m < minimum_m - tol:
        raise ValueError("Physical span is shorter than the selected mesh minimum.")
    count = max(0, int(math.floor((length_m + tol) / nominal_m)))
    cells = [nominal_m] * count
    remainder = length_m - math.fsum(cells)
    if remainder > tol:
        if remainder < minimum_m - tol and cells:
            cells[-1] += remainder
        else:
            cells.append(remainder)
    elif remainder:
        cells[-1] += remainder
    if not cells:
        cells = [length_m]
    return cells


# ==========================================================================
# Heater geometry and outlet grouping
# ==========================================================================


def heater_group(name: str) -> str:
    """Return the part of a heater link ID before the first double underscore."""
    return name.split("__", 1)[0]


def describe_heaters(
    links: Iterable[Mapping[str, str | float]],
    nodes: Mapping[str, Sequence[float]],
    *,
    allow_flat_legacy: bool = False,
) -> list[dict]:
    """
    Describe each heater by its members, ports and equivalent water cylinder.

    Parameters
    ----------
    links : iterable of dict
        Heater members with ``ID``, ``from_node``, ``to_node``, ``length_m`` and
        ``diameter_m``. Supplied ``heater_T_C`` values must agree within a group.
    nodes : mapping
        Node IDs mapped to physical (x, y, z) coordinates [m].
    allow_flat_legacy : bool, optional
        Omit a single ungrouped heater with no elevation difference when
        its height would otherwise be inferred from its endpoints.

    Returns
    -------
    list of dict
        Member and port IDs, total water volume [m³], centre coordinates,
        bottom and top elevations, height and equivalent water radius [m].

    Notes
    -----
    Members with the same ID prefix before ``__`` must form a connected tree.
    The nodes ``GROUP_bottom`` and ``GROUP_top`` define its vertical extent.
    An ungrouped single pipe can use its endpoints. The equivalent cylinder
    preserves the summed water volume and excludes the casing and insulation.
    """
    groups = {}
    for l in links:
        groups.setdefault(heater_group(l["ID"]), []).append(l)
    result = []
    for name, members in groups.items():
        adj = {}
        volume = 0.0
        temps = set()
        for l in members:
            a, b = l["from_node"], l["to_node"]
            L = float(l["length_m"])
            D = float(l["diameter_m"])
            if a == b or not all(isfinite(v) and v > 0 for v in [L, D]):
                raise ValueError(name + ": invalid heater member.")
            for n, o in [(a, b), (b, a)]:
                adj.setdefault(n, []).append(o)
            volume += pi * D**2 * L / 4
            if "heater_T_C" in l:
                temps.add(float(l["heater_T_C"]))
        seen = set()
        queue = [next(iter(adj))]
        while queue:
            n = queue.pop()
            if n not in seen:
                seen.add(n)
                queue.extend(adj[n])
        if len(seen) != len(adj):
            raise ValueError(name + ": disconnected heater group.")
        if len(members) != len(adj) - 1:
            raise ValueError(name + ": internal heater members must form a connected tree.")
        if len(temps) > 1 or any(not isfinite(t) for t in temps):
            raise ValueError(name + ": members need one common thermostat setting.")
        bottom, top = name + "_bottom", name + "_top"
        if bottom in adj and top in adj:
            b, t = nodes[bottom], nodes[top]
            z0, z1 = float(b[2]), float(t[2])
            x = (float(b[0]) + float(t[0])) / 2
            y = (float(b[1]) + float(t[1])) / 2
            basis = "named bottom/top nodes"
        elif len(members) == 1 and "__" not in members[0]["ID"]:
            points = [nodes[n] for n in adj]
            z0 = min(p[2] for p in points)
            z1 = max(p[2] for p in points)
            x = sum(p[0] for p in points) / 2
            y = sum(p[1] for p in points) / 2
            basis = "legacy single-pipe endpoints"
            if z1 <= z0 and allow_flat_legacy:
                continue
        else:
            raise ValueError(
                name + ": require " + bottom + " and " + top + " among the heater member nodes."
            )
        if not all(isfinite(v) for v in [x, y, z0, z1]) or z1 <= z0:
            raise ValueError(name + ": top must be above bottom with finite shell coordinates.")
        # Use all water in the group, including members that lead to side ports.
        H = z1 - z0
        result.append(
            dict(
                id=name,
                members=[l["ID"] for l in members],
                ports=[n for n, a in adj.items() if len(a) == 1],
                volume_m3=volume,
                x=x,
                y=y,
                z0=z0,
                z1=z1,
                height_m=H,
                radius_m=sqrt(volume / (pi * H)),
                envelope_basis="Equivalent usable-water cylinder from summed member volumes and "
                + basis
                + "; excludes casing/insulation.",
            )
        )
    return result


def network_heaters(ctx: SimulationContext) -> list[dict]:
    """
    Extract the heater groups of a prepared thermal network.

    Parameters
    ----------
    ctx : SimulationContext
        Network with thermal link types, prescribed heater temperatures and
        a horizontal drawing scale in map units per metre.

    Returns
    -------
    list of dict
        Heater descriptions from ``describe_heaters`` in physical coordinates.
        Single ungrouped heaters with flat endpoint geometry are omitted.
    """
    links = [
        dict(
            ID=n,
            from_node=p.start_node_name,
            to_node=p.end_node_name,
            length_m=p.length,
            diameter_m=p.diameter,
            heater_T_C=p.heater_temperature,
        )
        for n, p in ctx.wn.pipes()
        if getattr(p, "thermal_kind", None) == "heater"
    ]
    # The drawing scale applies to the plan axes. WNTR elevations are already in metres.
    unit = ctx.thermal_options.orientation_map_units_per_metre
    nodes = {
        n: (node.coordinates[0] / unit, node.coordinates[1] / unit, node.elevation)
        for n, node in ctx.wn.junctions()
    }
    return describe_heaters(links, nodes, allow_flat_legacy=True)


def resolve_group_resets(settings: dict, links: Mapping[str, Pipe]) -> dict:
    """
    Match each heater group outlet to one physical link for indicator tracking.

    Parameters
    ----------
    settings : dict
        Indicator settings. The optional ``reset_outlets`` mapping associates
        a link or heater group ID with an outlet node ID.
    links : mapping
        Physical network links keyed by ID.

    Returns
    -------
    dict
        A shallow copy of the settings with reset outlets keyed by link ID.
        An explicit link ID is retained. A group outlet must be an outer
        node connected to exactly one of its heater members.
    """
    result = dict(settings)
    resets = {}
    for name, node in settings.get("reset_outlets", {}).items():
        if name in links:
            resets[name] = node
            continue
        members = [
            (n, p)
            for n, p in links.items()
            if getattr(p, "thermal_kind", None) == "heater" and heater_group(n) == name
        ]
        candidates = [n for n, p in members if node in {p.start_node_name, p.end_node_name}]
        degree = sum(node in {p.start_node_name, p.end_node_name} for n, p in members)
        if degree != 1 or len(candidates) != 1:
            raise ValueError(name + ": reset must select an outer heater port on one group member.")
        resets[candidates[0]] = node
    result["reset_outlets"] = resets
    return result


# ==========================================================================
# Functional zones and design flow paths
# ==========================================================================

@dataclass
class NetworkClassification:
    """Classify physical links and expose any assignment needing design judgement."""

    domains: dict[str, str]
    roles: dict[str, str]
    reset_outlets: dict[str, str]
    unresolved: dict[str, str]

    def require_complete(self) -> None:
        """Report ambiguous and unreachable links before using the classification."""
        if self.unresolved:
            detail = ", ".join(f"{k} ({why})" for k, why in self.unresolved.items())
            raise ValueError(f"Unclassified links: {detail}")


# The functional domain and the velocity category are different decisions.
# The role retains the physical path, even for a cold feed serving only a mixer.
ROLE_DOMAINS = {
    "cold_main": "cold_water_distribution",
    "cold_terminal": "cold_water_distribution",
    "mixer_feed": "hot_water_distribution",
    "hot_supply": "hot_water_distribution",
    "mixed_supply": "hot_water_distribution",
    "fixture_mix": "hot_water_distribution",
    "return": "hot_water_distribution",
    "heater": "production",
    "heater_feed": "production",
    "heater_return": "production",
    "interstage": "production",
}


def classify_network(wn: WaterNetworkModel, inputs: NetworkInputs, *,
                     role_overrides=None, domain_overrides=None, terminal_mixers=None,
                     return_pumps=None) -> NetworkClassification:
    """
    Trace design paths between sources, heater ports, mixers, pumps and outlets.

    Parameters
    ----------
    wn : wntr.network.WaterNetworkModel
        EPANET network corresponding to the workbook.
    inputs : NetworkInputs
        Pipe types, flow columns and mixer users. A zero-flow column still
        marks a connected demand point.
    role_overrides : mapping, optional
        Explicit roles keyed by link ID. See ``ROLE_DOMAINS``.
    domain_overrides : mapping, optional
        Reporting domains keyed by classified link ID.
    terminal_mixers : iterable of str, optional
        Mixer IDs that supply fixtures directly. By default, a mixer supplying
        a single demand point is terminal.
    return_pumps : iterable of str, optional
        IDs of circulation pumps. The default includes all pumps.

    Returns
    -------
    NetworkClassification
        Roles, reporting domains, proposed heater reset points and unresolved
        assignments. Call ``require_complete()`` before using all assignments.

    Notes
    -----
    This is an optional convention for radial premise-plumbing networks with
    recirculation. A shared cold pipe stays in cold distribution up to the
    last direct cold use, including a draw at a heater inlet. A pipe serving
    only the cold port of a group or central mixer belongs to hot distribution.
    A dedicated heater feed is production.

    Start/end order is immaterial on ordinary pipes. Check valves, pumps and
    heater ports follow the declared direction. No instantaneous flow is used.
    Unreachable links and meshed components are reported for review. Resolve
    these with explicit roles, or provide a separate classification. Domain
    overrides only change the reporting boundary. Heater outlet resets are
    suggestions for through-flow heaters in series. Inspect them for other
    arrangements. Neither input object is altered.
    """
    import networkx as nx
    from collections import defaultdict

    kinds = inputs.pipes.element_type.to_dict()
    physical = {k for k, v in kinds.items() if v in ("pipe", "heater")}
    mixers = set(inputs.valves.index)
    draws = set(inputs.patterns.columns).intersection(wn.junction_name_list)
    if terminal_mixers is None:
        terminal_mixers = {m for m, users in inputs.valves["supplies"].items()
                           if len(users) == 1 and users[0] in draws}
    terminals = set(terminal_mixers)
    pumps = set(wn.pump_name_list if return_pumps is None else return_pumps)
    if terminals - mixers or pumps - set(wn.pump_name_list):
        raise ValueError("Unknown terminal mixer or circulation pump.")
    roles = {}
    issues = {}
    # Cut the graph at equipment. Keep pipes directly between an FCV and
    # its mixer on the same side of the mixer as the control valve.
    origins = {n: "source" for n in wn.reservoir_name_list}
    origins.update({n: "mixer" for n in mixers})
    # One junction can serve several purposes, such as a direct draw and
    # a heater inlet. Retain every use when classifying their common feed.
    sinks = defaultdict(set)
    for node in draws:
        sinks[node].add("draw")
    for k in pumps:
        pump = wn.get_link(k)
        origins[pump.end_node_name] = "pump"
        sinks[pump.start_node_name].add("pump")
    for m in mixers:
        for prefix in ("VC_", "VH_"):
            valve = wn.get_link(prefix + m)
            kind = ("terminal" if m in terminals else "group") if prefix == "VC_" else "hot"
            sinks[valve.start_node_name].add(kind)
            node, previous = valve.end_node_name, prefix + m
            while node != m:
                options = [k for k in wn.get_links_for_node(node) if k != previous]
                if len(options) != 1 or options[0] in roles or kinds.get(options[0]) != "pipe":
                    raise ValueError(f"Ambiguous path from {prefix}{m} to {m} at {node}.")
                previous = options[0]
                link = wn.get_link(previous)
                roles[previous] = {"terminal": "cold_terminal", "group": "mixer_feed",
                                   "hot": "mixed_supply" if m in terminals else "hot_supply"}[kind]
                node = link.end_node_name if link.start_node_name == node else link.start_node_name

    tree = nx.MultiGraph()
    outlets = {}
    for k, pipe in wn.pipes():
        a, b = pipe.start_node_name, pipe.end_node_name
        if kinds[k] == "heater":
            roles[k] = "heater"
            origins[b] = "heater"
            sinks[a].add("heater")
            outlets[b] = k
        elif k not in roles:
            tree.add_edge(a, b, key=k, inlet=a if pipe.check_valve else None)
    # Multiple legitimate paths can share a trunk. Track the destinations
    # served through each link to distinguish common and dedicated sections.
    uses = defaultdict(set)
    resets = {}
    for nodes in nx.connected_components(tree):
        part = tree.subgraph(nodes)
        if not nx.is_tree(part):
            issues.update({k: "meshed section" for _, _, k in part.edges(keys=True) if k in physical})
            continue
        for source in sorted(nodes & origins.keys()):
            origin = origins[source]
            previous = {}
            for u, v in nx.bfs_edges(part, source):
                if u != source and u not in previous:
                    continue
                k, attr = next(iter(part[u][v].items()))
                if attr["inlet"] is None or attr["inlet"] == u:
                    previous[v] = (u, k)
            destinations = ((node, kind) for node in sinks.keys() & previous.keys()
                            for kind in sinks[node])
            for end, target in destinations:
                if origin == "source":
                    role = {"heater": "heater_feed", "group": "mixer_feed",
                            "draw": "cold_terminal", "terminal": "cold_terminal"}.get(target)
                elif origin == "heater":
                    role = "interstage" if target == "heater" else "hot_supply"
                    if role == "hot_supply":
                        resets[outlets[source]] = source
                elif origin == "pump":
                    role = "heater_return" if target == "heater" else "return"
                elif source in terminals:
                    role = "fixture_mix"
                elif target == "pump":
                    role = "return"
                else:
                    role = "mixed_supply" if target == "draw" else "hot_supply"
                if role is None:
                    continue
                v = end
                while v != source:
                    u, k = previous[v]
                    if k in physical:
                        uses[k].add(role)
                    if part.degree(u) > 2 or u in sinks:
                        if role == "cold_terminal":
                            role = "cold_main"
                        elif origin == "mixer" and role == "return":
                            role = "hot_supply"
                        elif origin == "pump" and role == "heater_return":
                            role = "return"
                    v = u
    for k in sorted(physical - roles.keys()):
        assigned = uses[k]
        if len(assigned) == 1:
            roles[k] = next(iter(assigned))
        elif (assigned & {"cold_main", "cold_terminal"}
              and assigned <= {"cold_main", "cold_terminal", "mixer_feed", "heater_feed"}):
            roles[k] = "cold_main"
        elif assigned == {"mixer_feed", "return"}:
            roles[k] = "mixer_feed"
        elif assigned == {"mixer_feed", "heater_feed"}:
            roles[k] = "mixer_feed"
        elif assigned == {"mixed_supply", "hot_supply"}:
            roles[k] = "mixed_supply"
        else:
            issues.setdefault(k, " / ".join(sorted(assigned)) or "no permitted path")
    for k, role in (role_overrides or {}).items():
        if k not in physical or role not in ROLE_DOMAINS or (role == "heater") != (kinds[k] == "heater"):
            raise ValueError(f"Invalid role override {k} = {role}")
        roles[k] = role
        issues.pop(k, None)
    domains = {k: ROLE_DOMAINS[roles[k]] for k in sorted(roles)}
    for k, domain in (domain_overrides or {}).items():
        if k not in domains or domain not in {*ROLE_DOMAINS.values(), "circulation_return"}:
            raise ValueError(f"Invalid domain override {k} = {domain}")
        domains[k] = domain
    return NetworkClassification(domains, roles, resets, issues)


