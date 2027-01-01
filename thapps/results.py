"""Record results and read tables, time windows and indexed map and plot data."""

from __future__ import annotations

import base64
import csv
import gzip
import hashlib
import json
import math
import os
import re
import shutil
import struct
import time
import zlib
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from time import perf_counter

import numpy as np
import pandas as pd
from pandas.api.types import infer_dtype

# ==========================================================================
# Progress and elapsed time
# ==========================================================================


def emit(note, message):
    if note is print:
        print(message, flush=True)
    elif note is not None:
        note(message)


@contextmanager
def run_log(path, inputs, duration_s, *, reserve_gib=0):
    """Yield note and progress callbacks that log a run to a new file and the console.

    An optional free-space reserve pauses long runs until a further GiB is free.
    Reuse the parcel count from each report without traversing the network again.
    """
    if not math.isfinite(reserve_gib) or reserve_gib < 0:
        raise ValueError("The free-space reserve must be finite and non-negative.")
    path = Path(path)
    links = int(inputs.pipes.element_type.isin(("pipe", "heater")).sum())
    started = perf_counter()
    next_report = 0
    with ExitStack() as stack:
        log = None

        def start_log():
            nonlocal log
            log = stack.enter_context(path.open("x", encoding="utf-8"))
            check_space()

        def write(message):
            if log is None:
                start_log()
            print(message, file=log, flush=True)
            emit(print, message)

        def check_space():
            nonlocal started
            if not reserve_gib or shutil.disk_usage(path.parent).free > reserve_gib * 2**30:
                return
            paused = perf_counter()
            write(f"PAUSED | Keep open. Resuming above {reserve_gib + 1:g} GiB of free space.")
            while shutil.disk_usage(path.parent).free <= (reserve_gib + 1) * 2**30:
                time.sleep(30)
            started += perf_counter() - paused
            write("Continuing after space check.")

        def note(message):
            write(message)
            if "indexed" in str(message):
                check_space()

        def progress(report):
            nonlocal next_report
            t = report["time_s"]
            if t >= next_report or t == duration_s:
                eta = f"{(perf_counter() - started) * (duration_s - t) / t / 3600:.2f} h" if t else "pending"
                fraction = t / duration_s if duration_s else 1
                percent = f"{fraction:.2%}"
                if 0 < fraction < 1 and percent in ("0.00%", "100.00%"):
                    percent = "<0.01%" if fraction < 0.5 else ">99.99%"
                write(f"{t:,.0f}/{duration_s:,} s ({percent}) | "
                      f"{report['water_package_count']}/{links} parcels/links | ETA {eta}")
                next_report = t + 60
                check_space()

        # A new project's first message follows exclusive directory creation.
        # Existing directories still get an immediate file and free-space check.
        if path.parent.is_dir():
            start_log()
        yield note, progress


@contextmanager
def stage(note, label):
    emit(note, f"{label}...")
    started = perf_counter()
    try:
        yield
    except Exception:
        emit(note, f"{label}: failed after {perf_counter() - started:.1f} s.")
        raise
    else:
        emit(note, f"{label}: done in {perf_counter() - started:.1f} s.")


# ==========================================================================
# Compressed CSV tables
# ==========================================================================


def _column_schema(series):
    schema = {"dtype": str(series.dtype), "kind": infer_dtype(series, skipna=True)}
    if schema["dtype"] == "object" and schema["kind"].startswith("mixed"):

        def tag(value):
            if value is None or (isinstance(value, (float, np.floating)) and np.isnan(value)):
                return "null"
            if isinstance(value, (bool, np.bool_)):
                return "bool"
            if isinstance(value, (int, np.integer)):
                return "int"
            if isinstance(value, (float, np.floating)):
                return "float"
            if isinstance(value, str):
                return "str"
            raise ValueError("CSV result tables support scalar numeric, boolean and string values.")

        schema["value_types"] = [tag(value) for value in series]
    return schema


def write_csv_tables(tables, directory, *, compression="gzip", note=None, schema_directory=None):
    """Write one CSV per table; gzip is optional and needs no extra dependency."""
    if compression not in {None, "gzip"}:
        raise ValueError("CSV compression must be gzip or None.")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    manifest = {
        "schema_version": 2 if schema_directory is not None else 1,
        "format": "csv",
        "encoding": "utf-8",
        "compression": compression,
        "tables": {},
    }
    filenames = set()
    # At one-second intervals W and J can have a byte-identical CSV.
    # Keep both labelled entries and units, refer to one immutable payload
    # only if the entire frame (including axes and signed zero) is identical.
    power, energy = "Radial Heat Flowrate (W)", "Radial Heat Transferred (J)"
    share = False
    if schema_directory is not None and power in tables and energy in tables:
        a, b = tables[power], tables[energy]
        share = (a.index.identical(b.index) and a.columns.identical(b.columns)
                 and a.dtypes.equals(b.dtypes) and a.to_numpy().dtype == np.float64
                 and a.to_numpy().tobytes() == b.to_numpy().tobytes())
    for i, (label, frame) in enumerate(tables.items(), 1):
        slug = re.sub(r"[^a-zA-Z0-9]+", "_", label).strip("_").lower()
        filename = slug + (".csv.gz" if compression else ".csv")
        if not slug or filename in filenames:
            raise ValueError("CSV table names must map to distinct filenames.")
        filenames.add(filename)
        index_labels = [
            name if name is not None else f"_index_{i}" for i, name in enumerate(frame.index.names)
        ]
        if set(index_labels) & set(frame.columns) or len(set(index_labels)) != len(index_labels):
            raise ValueError(f"{label}: index and column labels must be distinct.")
        with stage(
            note,
            f"EXPORT: CSV table {i}/{len(tables)} '{label}' ({len(frame)} rows x {len(frame.columns)} columns)",
        ):
            if share and label == power:
                filename = "radial_heat_transferred_j.csv" + (".gz" if compression else "")
            elif compression:
                with gzip.open(
                    directory / filename,
                    "wt",
                    encoding="utf-8",
                    newline="",
                    compresslevel=4 if schema_directory is not None else 1,
                ) as stream:
                    frame.to_csv(stream, index_label=index_labels, lineterminator="\n")
            else:
                frame.to_csv(
                    directory / filename,
                    index_label=index_labels,
                    encoding="utf-8",
                    lineterminator="\n",
                )
        manifest["tables"][label] = {
            "file": filename,
            "rows": len(frame),
            "columns": list(frame.columns),
            "column_dtype": str(frame.columns.dtype),
            "columns_name": frame.columns.name,
            "index_names": list(frame.index.names),
            "index_labels": index_labels,
            "index_schema": [
                _column_schema(frame.index.get_level_values(j).to_series())
                for j in range(frame.index.nlevels)
            ],
            "column_schema": {str(name): _column_schema(frame[name]) for name in frame.columns},
            "units": "As stated in the table title and column names; operation tables labelled SI retain their SI column units.",
        }
        if schema_directory is not None:
            # Chunk headers/dtypes are mostly identical. Share their schema
            # once; retain only row-dependent mixed-value tags in each part.
            entry = manifest["tables"][label]
            shared = {k: v for k, v in entry.items() if k not in {"file", "rows"}}
            tags = {"index": {}, "columns": {}}
            for j, schema in enumerate(shared["index_schema"]):
                if "value_types" in schema:
                    tags["index"][str(j)] = schema.pop("value_types")
            for name, schema in shared["column_schema"].items():
                if "value_types" in schema:
                    tags["columns"][name] = schema.pop("value_types")
            encoded = json.dumps(
                shared, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
            schema_folder = Path(schema_directory).resolve()
            schema_folder.mkdir(parents=True, exist_ok=True)
            schema_path = schema_folder / (hashlib.sha256(encoded).hexdigest() + ".json")
            if not schema_path.exists():
                schema_path.write_bytes(encoded)
            manifest["tables"][label] = dict(
                file=entry["file"],
                rows=entry["rows"],
                schema_file=Path(os.path.relpath(schema_path, directory)).as_posix(),
            )
            if tags["index"] or tags["columns"]:
                manifest["tables"][label]["value_types"] = tags
    path = directory / "tables.json"
    path.write_text(json.dumps(manifest, indent=2, allow_nan=False), encoding="utf-8")
    return path


def _restore(series, schema):
    kind, dtype = schema["kind"], schema["dtype"]
    if "value_types" in schema:
        conversions = {
            "null": lambda x: None,
            "bool": lambda x: {"True": True, "False": False}[x],
            "int": int,
            "float": float,
            "str": str,
        }
        return pd.Series(
            [conversions[tag](value) for value, tag in zip(series, schema["value_types"])],
            index=series.index,
            dtype=dtype,
        )
    if kind in {"floating", "decimal", "mixed-integer-float"}:
        return series.where(series != "", np.nan).astype(float).astype(dtype)
    if kind == "integer":
        value = pd.to_numeric(series.where(series != "", np.nan), errors="raise")
        return value.astype(dtype)
    if kind == "boolean":
        if not series.isin(["True", "False", ""]).all():
            raise ValueError("Invalid boolean in saved CSV table.")
        value = series.map({"True": True, "False": False, "": None})
        return value.astype(dtype)
    if kind == "empty":
        return pd.Series([None] * len(series), index=series.index, dtype=dtype)
    return series.astype(dtype)


def _json_file(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _read_csv_frame(path, entry, wanted, table):
    """Read only the requested values and restore the original index and dtypes."""
    csv_path = (path.parent / entry["file"]).resolve()
    if not csv_path.is_relative_to(path.parent):
        raise ValueError("CSV path must remain inside its table folder.")
    labels = entry["index_labels"]
    names = [str(n) for n in wanted]
    usecols = labels + names
    schemas = entry["column_schema"]
    # Physical and heat histories can have thousands of float columns.
    # Parse these together, retaining the round-trip precision of the CSV.
    numeric = (
        len(labels) == 1
        and entry["index_schema"][0]["dtype"] == "int64"
        and all(schemas[name]["dtype"] == "float64" for name in names)
    )
    if numeric:
        frame = pd.read_csv(
            csv_path,
            usecols=usecols,
            keep_default_na=False,
            na_values=[""],
            float_precision="round_trip",
            index_col=labels[0],
        )
        if not len(frame):
            frame.index = pd.Index([], dtype="int64")
        elif frame.index.dtype != "int64":
            raise ValueError(f"{table}: expected integer report indices.")
        if not (frame.dtypes == "float64").all():
            frame = frame.astype("float64")
    else:
        frame = pd.read_csv(csv_path, dtype=str, keep_default_na=False, usecols=usecols)
        tags = entry.get("value_types", {})

        def restore(label, schema, group, key):
            types = tags.get(group, {}).get(key)
            if types is not None:
                # Never mutate the shared schema with a single chunk's tags.
                schema = dict(schema, value_types=types)
            if (schema["kind"], schema["dtype"]) != ("string", "object"):
                frame[label] = _restore(frame[label], schema)

        for j, schema in enumerate(entry["index_schema"]):
            restore(labels[j], schema, "index", str(j))
        for name in dict.fromkeys(names):
            restore(name, schemas[name], "columns", name)
        frame = frame.set_index(labels)
    if len(frame) != entry["rows"]:
        raise ValueError(f"{table}: saved row count does not match its manifest.")
    frame.index.names = entry["index_names"]
    if list(frame.columns) != names:
        frame = frame[names]
    frame.columns = pd.Index(
        wanted, dtype=entry.get("column_dtype", "object"), name=entry.get("columns_name")
    )
    return frame


_STREAM_HISTORY = "TMV Stream History (SI)"
_DEVICE_HISTORIES = {"TMV History (SI)", "Pump History (SI)"}


def data_directory(folder):
    """Resolve a case or an explicit data folder, including earlier flat exports."""
    path = Path(folder)
    child = path / "supporting_data"
    if not (path / "run_summary.json").exists() and (child / "run_summary.json").is_file():
        return child
    return path


class _ResultReader:
    """Share the selected chunk ranges and metadata for one read operation."""

    def __init__(self, folder, record, start, end):
        for bound in (start, end):
            if bound is not None and (not math.isfinite(bound) or bound < 0):
                raise ValueError("Choose finite nonnegative time limits.")
        if start is not None and end is not None and end < start:
            raise ValueError("The end of the time window must be at or after its start.")
        self.folder = data_directory(folder).resolve()
        self.record = record
        self.start = start
        self.end = end
        self.ranges = {}
        self.summary = record.get("summary", {})
        self.step = record.get("coupled", {}).get("time_step_s")
        if self.step is None:
            self.step = record.get("metadata", {}).get("time_step_s")
        # Bound the cache even when a single time series spans several days.
        self.json = lru_cache(maxsize=48)(_json_file)

    def _path(self, filename):
        path = (self.folder / filename).resolve()
        if not path.is_relative_to(self.folder):
            raise ValueError("Result path must remain inside its output folder.")
        return path

    def _select(self, frame):
        if self.start is not None:
            frame = frame.loc[frame.index.get_level_values(0) >= self.start]
        if self.end is not None:
            frame = frame.loc[frame.index.get_level_values(0) <= self.end]
        return frame

    def _parts(self, filename):
        """Scan once. Keep only matching offsets and paths, without heat event lists."""
        if filename in self.ranges:
            return self.ranges[filename]
        selected = []
        offset = count = 0
        last = -1
        with self._path(filename).open(encoding="utf-8-sig") as stream:
            for count, line in enumerate(stream, 1):
                part = json.loads(line)
                frames = part["frames"]
                a, b = part["start_time_s"], part["end_time_s"]
                # A TMV interval can start at the previous report. Only the
                # last report of each successive chunk must advance.
                if (
                    type(frames) is not int or frames < 1
                    or not 0 <= a <= b or not math.isfinite(b) or b <= last
                ):
                    raise ValueError(f"Invalid report range in chunk {count}.")
                if self.step and self.summary.get("report_frames") is not None:
                    final = offset + frames == self.summary["report_frames"]
                    expected = (offset + frames - 1) * self.step
                    if final:
                        expected = self.summary.get("duration_s", expected)
                    if a > offset * self.step or b != expected:
                        raise ValueError(f"Unexpected report times in chunk {count}.")
                last = b
                if (self.start is None or b >= self.start) and (self.end is None or a <= self.end):
                    part.pop("radial_reversals_J", None)
                    selected.append((offset, part))
                offset += frames
        storage = self.record.get("coupled", {}).get("result_storage", {})
        if (
            offset != self.summary.get("report_frames", offset)
            or offset != storage.get("report_frames", offset)
            or count != storage.get("committed_chunks", count)
        ):
            raise ValueError("The chunk index does not match the saved report or chunk count.")
        self.ranges[filename] = selected
        return selected

    def _check_reports(self, table, frame, offset, part):
        """Check report times before combining tables by row position."""
        if table == _STREAM_HISTORY:
            return
        times = frame.index
        if table in _DEVICE_HISTORIES:
            if not len(frame):
                return
            if not times.is_unique:
                raise ValueError(f"{table}: duplicate device report.")
            times = times.get_level_values(0).unique()
        if (
            len(times) != part["frames"] or not times.is_unique or not times.is_monotonic_increasing
            or times[0] < part["start_time_s"] or times[-1] != part["end_time_s"]
        ):
            raise ValueError(f"{table}: report times do not match the chunk index.")
        # The final report may be off the regular grid. Its timestamp
        # has already been checked against the end of this chunk.
        if self.step and not np.array_equal(
            times[:-1], np.arange(offset, offset + len(times) - 1) * self.step
        ):
            raise ValueError(f"{table}: saved times do not match the report grid.")

    def _csv(self, path, entry, columns, table):
        if "schema_file" in entry:
            shared = self.json(self._path(path.parent / entry["schema_file"]))
            entry = {**shared, **entry}
        wanted = entry["columns"] if columns is None else columns
        missing = set(wanted).difference(entry["columns"])
        if missing:
            raise KeyError(f"Unknown table columns: {missing}")
        return _read_csv_frame(path, entry, wanted, table)

    def read(self, table, group="results", columns=None, *, optional=False):
        if group not in {"results", "heat"}:
            raise ValueError("Result group must be results or heat.")
        if columns is not None:
            columns = [columns] if isinstance(columns, str) else list(columns)
        files = self.record["files"]
        path = self._path(files.get(f"{group}_csv") or files[group])
        if path.suffix.lower() == ".xlsx":
            levels = 2 if table in _DEVICE_HISTORIES or table == _STREAM_HISTORY else 1
            frame = pd.read_excel(path, sheet_name=table, index_col=list(range(levels)))
            return self._select(frame if columns is None else frame[columns])

        manifest = self.json(path)
        if manifest.get("schema_version") not in {1, 2} or manifest.get("format") not in {
            "csv", "chunked_csv",
        }:
            raise ValueError("Unsupported result-table manifest.")
        if optional and table not in manifest["tables"]:
            return pd.DataFrame()
        entry = manifest["tables"][table]
        if not entry.get("chunked"):
            return self._select(self._csv(path, entry, columns, table))

        frames = []
        for offset, part in self._parts(manifest["chunk_index"]):
            # An interval from the previous timestamp can extend this
            # chunk's range. Ordinary tables start at its first report.
            if self.end is not None and self.step and table != _STREAM_HISTORY:
                first = min(offset * self.step, part["end_time_s"])
                if first > self.end:
                    continue
            chunk = self._path(part[group])
            tables = self.json(chunk)["tables"]
            if table not in tables:
                # Optional stream rows belong to intervals, so a part can
                # legitimately contain none, even the very first part.
                if table == _STREAM_HISTORY:
                    continue
                raise ValueError(f"{table}: missing from {part[group]}.")
            selected = columns
            if selected is None and table not in _DEVICE_HISTORIES and table != _STREAM_HISTORY:
                selected = entry["columns"]
            frame = self._csv(chunk, tables[table], selected, table)
            self._check_reports(table, frame, offset, part)
            frames.append(self._select(frame))
        if frames:
            return pd.concat(frames, axis=0) if len(frames) > 1 else frames[0]

        # No matching part. The top-level manifest already describes the
        # headings, even if the first chunk lacks an optional stream table.
        names = entry["index_names"]
        index = (
            pd.Index([], name=names[0]) if len(names) == 1
            else pd.MultiIndex.from_arrays([[] for _ in names], names=names)
        )
        headings = pd.Index(entry["columns"], name=entry.get("columns_name"))
        empty = pd.DataFrame(index=index, columns=headings)
        return empty if columns is None else empty[columns]


def read_result_table(
    folder, record, table, *, group="results", start_time_s=None, end_time_s=None, columns=None
):
    """Read one Excel or CSV table, including both requested time limits.

    For a single time series specify its column name. A list selects several
    columns in the requested order. Streamed histories read only the relevant
    chunks. TMV stream intervals are selected by their start time.
    """
    return _ResultReader(folder, record, start_time_s, end_time_s).read(table, group, columns)


# ==========================================================================
# Physical results and summaries
# ==========================================================================

# Reporting conversion uses the same reference density/gravity as the boundary.
KPA_PER_METRE = 9.80665


WALL_TABLES = {
    "inner": "Inner Wall Temperature (C)",
    "nowTWPE": "Surface TWPE (eq h)",
    "nowLR": "Surface TLRP (log10)",
}


def _temperature_frames(run):
    times = pd.Index(run.results.node["demand"].index, name="Time (s)")
    result = {}
    for kind in ("nodes", "links"):
        records = run.temperatures[kind]
        if len(records) != len(times):
            raise ValueError("Temperature histories must match the hydraulic report grid.")
        frame = pd.DataFrame(records, index=times)
        if not np.isfinite(frame.to_numpy(dtype=float)).all():
            raise ValueError("Cannot export nonfinite physical temperatures.")
        result[kind] = frame
    return result


def build_design_tables(run, inputs, *, pressure_requirements_m=None, velocity_limits_m_s=None):
    """Final values and extrema over saved frames; no steady-state declaration.

    Pressure requirements apply during nonzero fixture draws. Velocity limits
    apply to ordinary physical pipes. Missing limits remain unassessed. Sampled
    extrema are labelled explicitly; unsaved hydraulic/thermal extrema cannot
    be recovered from the reporting tables.
    """
    pressure_requirements_m = dict(pressure_requirements_m or {})
    velocity_limits_m_s = dict(velocity_limits_m_s or {})
    wn, result = run.network, run.results
    temperatures = _temperature_frames(run)
    fixture_ids = [n for n in inputs.patterns if n in wn.junction_name_list]
    ordinary = [n for n, p in wn.pipes() if p.thermal_kind == "pipe"]
    if set(pressure_requirements_m) - set(fixture_ids) or set(velocity_limits_m_s) - set(ordinary):
        raise ValueError("Report limits reference unknown fixtures or nonordinary pipes.")
    for value in list(pressure_requirements_m.values()) + list(velocity_limits_m_s.values()):
        if not np.isfinite(value) or value < 0:
            raise ValueError("Report limits must be finite and nonnegative.")
    zero = run.summary["numerical_options"]["transport"]["zero_flow_tolerance_m3_s"]
    fixture_rows = []
    for name in fixture_ids:
        q = result.node["demand"][name]
        p = result.node["pressure"][name]
        t = temperatures["nodes"][name]
        draws = q > zero
        required = pressure_requirements_m.get(name)
        minimum = float(p[draws].min()) if draws.any() else None
        final_active = bool(q.iloc[-1] > zero)
        fixture_rows.append(
            dict(
                ID=name,
                demand_final_Lmin=float(q.iloc[-1] * 60000),
                demand_peak_reported_Lmin=float(q.max() * 60000),
                pressure_final_m=float(p.iloc[-1]),
                pressure_final_kPa=float(p.iloc[-1] * KPA_PER_METRE),
                pressure_min_drawing_m=minimum,
                pressure_required_m=required,
                pressure_required_kPa=(required * KPA_PER_METRE if required is not None else None),
                pressure_final_active=final_active,
                pressure_deficit_final_m=(
                    max(0.0, required - p.iloc[-1])
                    if required is not None and final_active
                    else None
                ),
                pressure_deficit_final_kPa=(
                    max(0.0, required - p.iloc[-1]) * KPA_PER_METRE
                    if required is not None and final_active
                    else None
                ),
                pressure_margin_final_m=(
                    float(p.iloc[-1] - required) if required is not None and final_active else None
                ),
                pressure_final_pass=(
                    bool(p.iloc[-1] >= required) if required is not None and final_active else None
                ),
                pressure_min_reported_pass=(
                    bool(minimum >= required)
                    if required is not None and minimum is not None
                    else None
                ),
                temperature_final_C=float(t.iloc[-1]),
                temperature_min_reported_C=float(t.min()),
                temperature_max_reported_C=float(t.max()),
            )
        )
    fixtures = pd.DataFrame(fixture_rows).set_index("ID") if fixture_rows else pd.DataFrame()
    pipe_rows = []
    for name in ordinary:
        pipe = wn.get_link(name)
        q = result.link["flowrate"][name] * 60000
        v = result.link["velocity"][name].abs()
        t = temperatures["links"][name]
        limit = velocity_limits_m_s.get(name)
        pipe_rows.append(
            dict(
                ID=name,
                material=inputs.pipes.loc[name, "pipe_material"],
                diameter_inner_mm=pipe.diameter * 1000,
                wall_mm=pipe.e_link * 1000,
                length_m=pipe.length,
                minor_loss_K=pipe.minor_loss,
                head_loss_final_m=(
                    float(
                        np.sign(q.iloc[-1])
                        * (
                            result.node["head"].iloc[-1][pipe.start_node_name]
                            - result.node["head"].iloc[-1][pipe.end_node_name]
                        )
                    )
                    if abs(q.iloc[-1]) > zero * 60000
                    else 0.0
                ),
                flow_final_Lmin=float(q.iloc[-1]),
                flow_peak_abs_reported_Lmin=float(q.abs().max()),
                velocity_final_m_s=float(v.iloc[-1]),
                velocity_peak_reported_m_s=float(v.max()),
                velocity_limit_m_s=limit,
                velocity_final_pass=(
                    bool(v.iloc[-1] <= limit + 1e-8) if limit is not None else None
                ),
                velocity_peak_reported_pass=(
                    bool(v.max() <= limit + 1e-8) if limit is not None else None
                ),
                bulk_temperature_final_C=float(t.iloc[-1]),
                bulk_temperature_min_reported_C=float(t.min()),
                bulk_temperature_max_reported_C=float(t.max()),
            )
        )
    pipes = pd.DataFrame(pipe_rows).set_index("ID") if pipe_rows else pd.DataFrame()
    mixer_rows = []
    if not run.tmvs.empty:
        for name, group in run.tmvs.groupby(level="name", sort=False):
            last = group.iloc[-1]
            active = last.requested_flow_m3_s > zero
            automatic = last["mode"] == "automatic"
            bracketed = (
                (
                    min(last.hot_inlet_T_C, last.cold_inlet_T_C)
                    <= last.target_T_C
                    <= max(last.hot_inlet_T_C, last.cold_inlet_T_C)
                )
                if automatic
                else None
            )
            mixer_rows.append(
                dict(
                    ID=name,
                    mode=last["mode"],
                    target_C=last.target_T_C,
                    hot_inlet_final_C=last.hot_inlet_T_C,
                    cold_inlet_final_C=last.cold_inlet_T_C,
                    mixed_node_final_C=last.node_mixed_T_C,
                    active_final=bool(active),
                    target_bracketed_final=bracketed,
                    target_error_final_C=(
                        last.node_mixed_T_C - last.target_T_C if automatic and active else None
                    ),
                    requested_final_Lmin=last.requested_flow_m3_s * 60000,
                    hot_actual_final_Lmin=last.hot_actual_m3_s * 60000,
                    cold_actual_final_Lmin=last.cold_actual_m3_s * 60000,
                    hot_status_final=last.hot_status,
                    cold_status_final=last.cold_status,
                )
            )
    tmvs = pd.DataFrame(mixer_rows).set_index("ID") if mixer_rows else pd.DataFrame()
    pumps = (
        run.pumps.groupby(level="name", sort=False).tail(1).copy()
        if not run.pumps.empty
        else pd.DataFrame()
    )
    if not pumps.empty:
        pumps.index = pumps.index.droplevel("time_s")
        for field in list(pumps.columns):
            if field.endswith("_m3_s"):
                pumps[field.replace("m3_s", "Lmin")] = pumps.pop(field) * 60000

    def failures(frame, field):
        return int((frame[field].dropna() == False).sum()) if field in frame else 0

    summary = dict(
        model_status=run.summary["status"],
        scope="Physical results and checks against supplied limits",
        duration_s=int(result.node["demand"].index[-1]),
        report_frames=len(result.node["demand"]),
        snapshot_only=bool(result.node["demand"].index[-1] == 0),
        fixtures=len(fixtures),
        ordinary_pipes=len(pipes),
        tmvs=len(tmvs),
        fixture_pressure_final_failures=failures(fixtures, "pressure_final_pass"),
        fixture_pressure_reported_min_failures=failures(fixtures, "pressure_min_reported_pass"),
        pipe_velocity_final_flags=failures(pipes, "velocity_final_pass"),
        pipe_velocity_reported_peak_flags=failures(pipes, "velocity_peak_reported_pass"),
        pipes_without_velocity_limit=sum(n not in velocity_limits_m_s for n in ordinary),
        fixtures_without_pressure_requirement=sum(
            n not in pressure_requirements_m for n in fixture_ids
        ),
        minimum_reported_fixture_pressure_m=(
            float(result.node["pressure"][fixture_ids].min().min()) if fixture_ids else None
        ),
        maximum_reported_pipe_velocity_m_s=(
            float(result.link["velocity"][ordinary].abs().max().max()) if ordinary else None
        ),
    )
    summary_table = pd.DataFrame(list(summary.items()), columns=["Metric", "Value"])
    return {
        "Summary": summary_table,
        "Fixtures": fixtures,
        "Pipes": pipes,
        "TMV Summary": tmvs,
        "Pump Summary": pumps,
    }, summary


def build_result_tables(run, design_tables):
    """All saved physical frames with explicit display units and operation tables."""
    temperatures = _temperature_frames(run)
    result = run.results
    tables = dict(design_tables)
    tables.update(
        {
            "Node Temperature (C)": temperatures["nodes"],
            "Link Temperature (C)": temperatures["links"],
            "Node Pressure (m)": result.node["pressure"],
            "Node Head (m)": result.node["head"],
            "Node Demand (L_min)": result.node["demand"] * 60000,
            "Link Flow (L_min)": result.link["flowrate"] * 60000,
            "Link Velocity (m_s)": result.link["velocity"],
            "Link Status": result.link["status"],
            "FCV Setting (L_min)": result.link["setting"] * 60000,
            "TMV History (SI)": run.tmvs,
            "Pump History (SI)": run.pumps,
            "Diagnostics (SI)": run.diagnostics,
            "Ri Diagnostics": pd.DataFrame(run.summary["richardson_diagnostic"]["interfaces"]),
        }
    )
    for key, label in WALL_TABLES.items():
        if key in run.temperatures:
            data = run.temperatures[key]
            times = temperatures["links"].index
            if len(data) != len(times):
                raise ValueError(f"Unexpected number of reports in {label}.")
            frame = pd.DataFrame(data, index=times)
            if not np.isfinite(frame.values).all():
                raise ValueError(f"Nonfinite data in {label}.")
            tables[label] = frame
    if run.tmv_streams is not None and not run.tmv_streams.empty:
        tables[_STREAM_HISTORY] = run.tmv_streams.set_index(["start_time_s", "name"])
    return tables


def _json_default(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(f"Cannot serialise {type(value).__name__}.")


def _dashboard_pipe_properties(inputs):
    """Record only the construction data used by the map, keyed by original link ID."""
    return {
        row.ID: {
            "pipe_material": row.pipe_material,
            "insulation_mm": round(float(row.e_insulator_m) * 1000, 10),
            "k_insulator_W_mK": float(row.k_insulator_W_mK) if row.e_insulator_m > 0 else None,
            "insulation_product": row.insulation_product,
        }
        for row in inputs.pipes.itertuples(index=False)
        if row.element_type == "pipe"
    }


def export_coupled_run(
    run,
    inputs,
    output_dir,
    *,
    label="network",
    metadata=None,
    pressure_requirements_m=None,
    velocity_limits_m_s=None,
    note=None,
    export_format="excel",
    csv_compression="gzip",
):
    """Connect coupled data to Excel exports and a machine-readable run record.

    A new output folder is required, protecting previous runs. The existing heat
    workbook writer is reused with the coupled-grid adapter.
    """
    output_dir = Path(output_dir)
    if export_format not in {"excel", "csv", "both"}:
        raise ValueError("export_format must be excel, csv or both.")
    if csv_compression not in {None, "gzip"}:
        raise ValueError("csv_compression must be gzip or None.")
    if hasattr(run, "storage_path"):
        if export_format != "csv":
            raise ValueError("Streamed results are already stored as gzip CSV chunks.")
        output_dir = data_directory(output_dir)
        if output_dir.resolve() != run.storage_path:
            raise ValueError("Streamed export must use its existing result folder.")
        path = output_dir / "run_summary.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["metadata"].update(metadata or {})
        record["metadata"].update(
            export_format="csv", csv_compression="gzip", result_storage="stream"
        )
        atomic_json(path, record)
        emit(note, "Saved the simulation records and summary.")
        return record, {
            **{key: output_dir / value for key, value in record["files"].items()},
            "summary": path,
        }
    if output_dir.exists():
        raise FileExistsError(f"Output folder already exists: {output_dir}. Choose a new folder.")
    if not label or any(
        c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in label
    ):
        raise ValueError("The output label must contain letters, numbers, underscores or hyphens.")
    started = perf_counter()
    with stage(note, "EXPORT: Building design and physical result tables"):
        design, summary = build_design_tables(
            run,
            inputs,
            pressure_requirements_m=pressure_requirements_m,
            velocity_limits_m_s=velocity_limits_m_s,
        )
        tables = build_result_tables(run, design)
    with stage(note, "EXPORT: Building heat result tables"):
        from .heat_loss import build_coupled_heat_loss_tables

        heat_tables = build_coupled_heat_loss_tables(run)
    for table in list(tables.values()) + list(heat_tables.values()):
        if export_format in {"excel", "both"} and (
            len(table) + table.columns.nlevels > 1048576
            or len(table.columns) + table.index.nlevels > 16384
        ):
            raise ValueError(
                "A result table exceeds Excel worksheet limits; use a shorter run/report interval."
            )
    output_dir.mkdir(parents=True)
    outputs = {}
    if export_format in {"excel", "both"}:
        physical = output_dir / f"results_{label}.xlsx"
        with stage(note, f"EXPORT: Writing {physical.name}"):
            with pd.ExcelWriter(physical, engine="openpyxl") as writer:
                for i, (sheet, frame) in enumerate(tables.items(), 1):
                    with stage(
                        note,
                        f"EXPORT: Worksheet {i}/{len(tables)} '{sheet}' ({len(frame)} rows x {len(frame.columns)} columns)",
                    ):
                        frame.to_excel(writer, sheet_name=sheet, freeze_panes=(1, 1))
                        ws = writer.sheets[sheet]
                        ws.auto_filter.ref = ws.dimensions
                        ws.column_dimensions["A"].width = 28
                emit(note, f"EXPORT: Saving/compressing {physical.name}; please wait...")
        from .heat_loss import export_heat_loss_tables

        heat = export_heat_loss_tables(heat_tables, label, output_dir, note=note)
        outputs.update(results=physical, heat=heat)
    if export_format in {"csv", "both"}:
        physical_csv = write_csv_tables(
            tables, output_dir / "results_csv", compression=csv_compression, note=note
        )
        heat_csv = write_csv_tables(
            heat_tables, output_dir / "heat_csv", compression=csv_compression, note=note
        )
        outputs.update(results_csv=physical_csv, heat_csv=heat_csv)
        if export_format == "csv":
            outputs.update(results=physical_csv, heat=heat_csv)
    record = dict(
        summary=summary,
        metadata=dict(metadata or {}),
        coupled=run.summary,
        files={key: value.relative_to(output_dir).as_posix() for key, value in outputs.items()},
    )
    record["metadata"].update(export_format=export_format, csv_compression=csv_compression)
    record["metadata"]["export_wall_s"] = perf_counter() - started
    record_path = output_dir / "run_summary.json"
    with stage(note, "EXPORT: Writing run_summary.json"):
        record_path.write_text(
            json.dumps(record, indent=2, default=_json_default, allow_nan=False),
            encoding="utf-8",
        )
    emit(
        note,
        f"EXPORT: All files saved in {output_dir} ({perf_counter() - started:.1f} s).",
    )
    return record, {**outputs, "summary": record_path}


# ==========================================================================
# Chunked storage and windowed reads
# ==========================================================================


def _default(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(type(value).__name__)


def atomic_json(path, value):
    tmp = path.with_name(path.name + ".pending")
    encoded = json.dumps(value, default=_default, allow_nan=False, indent=2) + "\n"

    def commit():
        tmp.write_text(encoded, encoding="utf-8")
        tmp.replace(path)

    retry_file_lock(commit)


def retry_file_lock(operation, *, note=None):
    """Bounded retry for Windows sharing/access locks; other I/O errors propagate."""
    delays = (0.05, 0.1, 0.2, 0.4, 0.8, 1.6)
    for attempt in range(len(delays) + 1):
        try:
            return operation()
        except PermissionError:
            if attempt == len(delays):
                raise
            if attempt == 0 and note:
                note("STORAGE: temporary access/sharing lock; retrying the same file commit.")
            time.sleep(delays[attempt])


def _plotting_data(legend, results, temperatures, summary):
    """Attach the same fixture selection and activity rule as the design tables."""
    transport = summary.get("numerical_options", {}).get("transport", {})
    return dict(
        legend=legend,
        results=results,
        temperatures=temperatures,
        fixture_ids=summary.get("fixture_ids"),
        zero_flow_tolerance_m3_s=transport.get("zero_flow_tolerance_m3_s", 2e-8),
    )


@dataclass
class StreamedCoupledResults:
    network: object
    summary: dict
    storage_path: Path
    dashboard_path: Path | None = None
    dashboard_opener: Path | None = None
    dashboard_error: str | None = None

    def read_window(self, start_time_s, end_time_s):
        """Materialise only an explicitly selected report-time interval."""
        return load_window(self, start_time_s, end_time_s)

    def for_plotting(self, legend="Coupled", *, start_time_s=None, end_time_s=None):
        if start_time_s is None or end_time_s is None:
            raise ValueError(
                "Streamed results need an explicit plotting time window. Use read_window(start_s,end_s)."
            )
        record = _json_file(self.storage_path / "run_summary.json")
        reader = _ResultReader(self.storage_path, record, start_time_s, end_time_s)
        results, temperatures = _physical_window(reader)
        summary = dict(self.summary)
        summary.setdefault("fixture_ids", record.get("metadata", {}).get("fixture_ids"))
        return _plotting_data(legend, results, temperatures, summary)

    @property
    def results(self):
        raise ValueError(
            "Histories are on disk. Use read_window(start_s,end_s) or read_result_table with a time window."
        )


class ChunkedResultStore:
    def __init__(
        self,
        folder,
        inputs,
        *,
        pressure_requirements_m=None,
        velocity_limits_m_s=None,
        chunk_frames=120,
        note=None,
        project=False,
    ):
        if isinstance(chunk_frames, bool) or not isinstance(chunk_frames, int) or chunk_frames < 1:
            raise ValueError("chunk_frames must be a positive integer.")
        self.folder = Path(folder).resolve()
        self.folder.mkdir(parents=True, exist_ok=False)
        if project:
            self.folder = self.folder / "supporting_data"
            self.folder.mkdir()
        (self.folder / "chunks").mkdir()
        self.inputs = inputs
        self.pressure = dict(pressure_requirements_m or {})
        self.velocity = dict(velocity_limits_m_s or {})
        self.chunk_frames = chunk_frames
        self.note = note
        self.frames = 0
        self.parts = 0
        self.maximum_buffer_frames = 0
        self.design = None
        self.design_summary = None
        self.heat_totals = None
        self.schemas = {"results": {}, "heat": {}}
        self.table_rows = {"results": {}, "heat": {}}
        self.write_wall_s = 0.0
        self.closed = False
        self.metadata = {}
        self.event_files = 0
        self._pending_chunk = None
        self._incomplete_write = None
        self._last_committed_range = None
        self._status("RUNNING")

    def _status(self, status, error=None):
        atomic_json(
            self.folder / "stream_status.json",
            dict(
                status=status,
                report_frames=self.frames,
                committed_chunks=self.parts,
                last_report_time_s=(self.design_summary or {}).get("duration_s"),
                maximum_buffer_frames=self.maximum_buffer_frames,
                chunk_frames=self.chunk_frames,
                pending_chunk=(self._pending_chunk["target"].name if self._pending_chunk else None),
                write_wall_s=self.write_wall_s,
                error=error,
            ),
        )

    def save_events(self, events, kind):
        """Replace large native evidence in live event lists with file references."""
        for i, event in enumerate(events):
            if "original_failure" not in event:
                continue
            destination = self.folder / "events"
            destination.mkdir(exist_ok=True)
            path = destination / f"{kind}_{i:06d}.json.gz"
            with gzip.open(path, "wt", encoding="utf-8", compresslevel=1) as f:
                json.dump(event, f, default=_default, allow_nan=False)
            events[i] = {k: v for k, v in event.items() if k != "original_failure"}
            events[i]["evidence_file"] = path.relative_to(self.folder).as_posix()
            self.event_files += 1

    def _merged_design(self, design, summary):
        if self.design is None:
            return design, summary
        old = self.design
        for name, fields in {
            "Fixtures": {
                "demand_peak_reported_Lmin": "max",
                "pressure_min_drawing_m": "min",
                "temperature_min_reported_C": "min",
                "temperature_max_reported_C": "max",
            },
            "Pipes": {
                "flow_peak_abs_reported_Lmin": "max",
                "velocity_peak_reported_m_s": "max",
                "bulk_temperature_min_reported_C": "min",
                "bulk_temperature_max_reported_C": "max",
            },
        }.items():
            # A pump-only loop has no fixture rows to merge.
            if design[name].empty and old[name].empty:
                continue
            for col, operation in fields.items():
                design[name][col] = pd.concat([old[name][col], design[name][col]], axis=1).agg(
                    operation, axis=1
                )
        f = design["Fixtures"]
        p = design["Pipes"]
        if not f.empty:
            f["pressure_min_reported_pass"] = [
                (bool(v >= r) if pd.notna(v) and pd.notna(r) else None)
                for v, r in zip(f.pressure_min_drawing_m, f.pressure_required_m)
            ]
            summary["fixture_pressure_reported_min_failures"] = int(
                (f.pressure_min_reported_pass.dropna() == False).sum()
            )
        if not p.empty:
            p["velocity_peak_reported_pass"] = [
                (bool(v <= r + 1e-8) if pd.notna(r) else None)
                for v, r in zip(p.velocity_peak_reported_m_s, p.velocity_limit_m_s)
            ]
            summary["pipe_velocity_reported_peak_flags"] = int(
                (p.velocity_peak_reported_pass.dropna() == False).sum()
            )
        for label, operation in [
            ("minimum_reported_fixture_pressure_m", min),
            ("maximum_reported_pipe_velocity_m_s", max),
        ]:
            values = [v for v in (self.design_summary[label], summary[label]) if v is not None]
            summary[label] = operation(values) if values else None
        return design, summary

    def append(self, batch):
        from .heat_loss import build_coupled_heat_loss_tables

        started = perf_counter()
        count = len(batch.results.node["demand"])
        if not count:
            return
        if count > self.chunk_frames:
            raise ValueError("Report buffer exceeded configured chunk_frames.")
        times = batch.results.node["demand"].index
        signature = (float(times[0]), float(times[-1]), count)
        if self._incomplete_write is not None:
            raise RuntimeError(
                "The pending chunk write is incomplete; preserving it and all committed chunks."
            ) from self._incomplete_write
        if self._pending_chunk is not None:
            if self._pending_chunk["signature"] != signature:
                raise RuntimeError("A different chunk cannot replace an uncommitted chunk.")
            try:
                self._commit_pending()
            finally:
                self.write_wall_s += perf_counter() - started
            return
        if signature == self._last_committed_range:
            # The caller may retry the same flush after a status-file failure.
            self._status("RUNNING")
            return
        if self._last_committed_range is not None and signature[0] <= self._last_committed_range[1]:
            raise ValueError("Chunk report times must increase without overlap.")
        design, summary = build_design_tables(
            batch,
            self.inputs,
            pressure_requirements_m=self.pressure,
            velocity_limits_m_s=self.velocity,
        )
        physical = build_result_tables(batch, {})
        physical.pop("Ri Diagnostics", None)
        heat = build_coupled_heat_loss_tables(batch)
        totals = heat.pop("Heat Loss Summary (kJ)").set_index("Metric")["Total (kJ)"]
        combined_heat = (
            totals if self.heat_totals is None else self.heat_totals.add(totals, fill_value=0)
        )
        design, summary = self._merged_design(design, summary)
        part = f"part_{self.parts:06d}"
        temporary = self.folder / "chunks" / (part + ".pending")
        if temporary.exists() or (self.folder / "chunks" / part).exists():
            raise FileExistsError(
                "An unexpected pending/completed chunk already exists; it will not be overwritten."
            )
        temporary.mkdir()
        manifests = {}
        low = []
        high = []
        schemas = {g: dict(v) for g, v in self.schemas.items()}
        row_counts = {g: dict(v) for g, v in self.table_rows.items()}
        try:
            for group, tables in [("results", physical), ("heat", heat)]:
                manifest = write_csv_tables(
                    tables,
                    temporary / group,
                    compression="gzip",
                    schema_directory=self.folder / "schemas",
                )
                data = json.loads(manifest.read_text(encoding="utf-8"))
                for label, entry in data["tables"].items():
                    if "schema_file" in entry:
                        entry = {
                            **json.loads((manifest.parent / entry["schema_file"]).read_text(encoding="utf-8")),
                            **entry,
                        }
                    schemas[group].setdefault(
                        label,
                        {
                            k: v
                            for k, v in entry.items()
                            if k
                            not in {
                                "file",
                                "rows",
                                "column_schema",
                                "index_schema",
                                "schema_file",
                                "value_types",
                            }
                        },
                    )
                    row_counts[group][label] = row_counts[group].get(label, 0) + entry["rows"]
                    if len(tables[label]):
                        group_times = tables[label].index.get_level_values(0)
                        low.append(float(group_times.min()))
                        high.append(float(group_times.max()))
                manifests[group] = f"chunks/{part}/{group}/tables.json"
        except BaseException as error:
            self._incomplete_write = error
            raise
        # Only opposing subinterval transfers require a separate entry.
        # Keep this sparse list in the same transaction as the chunk.
        cancelled = [
            (time, name, amount)
            for name, values in batch.heat.items()
            for time, amount in values.get("radial_reversals_J", {}).items()
        ]
        if cancelled:
            manifests["radial_reversals_J"] = cancelled
        index = self.folder / "chunks.jsonl"
        self._pending_chunk = dict(
            signature=signature,
            temporary=temporary,
            target=self.folder / "chunks" / part,
            renamed=False,
            indexed=False,
            applied=False,
            index_offset=index.stat().st_size if index.exists() else 0,
            index_bytes=(
                json.dumps(
                    dict(start_time_s=min(low), end_time_s=max(high), frames=count, **manifests)
                )
                + "\n"
            ).encode(),
            count=count,
            design=design,
            summary=summary,
            heat=combined_heat,
            schemas=schemas,
            row_counts=row_counts,
        )
        self.write_wall_s += perf_counter() - started
        started = perf_counter()
        try:
            self._commit_pending()
        finally:
            self.write_wall_s += perf_counter() - started

    def _commit_pending(self):
        pending = self._pending_chunk
        if not pending["renamed"]:
            retry_file_lock(lambda: pending["temporary"].rename(pending["target"]), note=self.note)
            pending["renamed"] = True
        if not pending["indexed"]:

            def index_commit():
                # An fsync/access failure can occur after a partial/full write.
                # Repair only this transaction's matching suffix, never an
                # earlier committed record or an unknown competing write.
                with (self.folder / "chunks.jsonl").open("a+b") as f:
                    f.seek(0, 2)
                    size = f.tell()
                    offset = pending["index_offset"]
                    data = pending["index_bytes"]
                    if size < offset or size > offset + len(data):
                        raise RuntimeError("Unexpected chunk-index size during commit.")
                    f.seek(offset)
                    existing = f.read()
                    if existing != data[: len(existing)]:
                        raise RuntimeError("Chunk-index suffix differs from pending commit.")
                    if len(existing) < len(data):
                        f.seek(offset)
                        f.truncate()
                        f.write(data)
                    f.flush()
                    os.fsync(f.fileno())

            retry_file_lock(index_commit, note=self.note)
            pending["indexed"] = True
        if not pending["applied"]:
            self.design = pending["design"]
            self.design_summary = pending["summary"]
            self.heat_totals = pending["heat"]
            self.schemas = pending["schemas"]
            self.table_rows = pending["row_counts"]
            self.frames += pending["count"]
            self.parts += 1
            self.maximum_buffer_frames = max(self.maximum_buffer_frames, pending["count"])
            self.design_summary["report_frames"] = self.frames
            self._last_committed_range = pending["signature"]
            pending["applied"] = True
        self._status("RUNNING")
        self._pending_chunk = None
        if self.note and (self.parts == 1 or self.parts % 5 == 0):
            self.note(
                f"STORAGE: committed {self.frames} report frames in {self.parts} chunks; "
                f"last report t={self.design_summary['duration_s']} s; write time={self.write_wall_s:.1f} s."
            )

    def finish(self, summary, network, *, status="COMPLETED", error=None):
        if self.closed:
            return StreamedCoupledResults(network, summary, self.folder)
        if self.design is None:
            self._status(status, error)
            self.closed = True
            return StreamedCoupledResults(network, summary, self.folder)
        self.design_summary["model_status"] = (
            summary.get("status", "INCOMPLETE") if status == "COMPLETED" else "INCOMPLETE"
        )
        self.design_summary["report_frames"] = self.frames
        self.design["Summary"] = pd.DataFrame(
            list(self.design_summary.items()), columns=["Metric", "Value"]
        )
        self.design["Ri Diagnostics"] = pd.DataFrame(
            summary.get("richardson_diagnostic", {}).get("interfaces", [])
        )
        compact_heat = {
            "Heat Loss Summary (kJ)": self.heat_totals.rename("Total (kJ)")
            .rename_axis("Metric")
            .reset_index()
        }
        files = {}
        for group, tables in [("results", self.design), ("heat", compact_heat)]:
            path = write_csv_tables(
                tables, self.folder / (group + "_csv"), compression="gzip", note=self.note
            )
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest.update(
                schema_version=2,
                format="chunked_csv",
                chunk_index="chunks.jsonl",
                chunk_group=group,
            )
            for label, entry in self.schemas[group].items():
                if label in manifest["tables"]:
                    raise ValueError("Duplicate compact/history table label.")
                manifest["tables"][label] = dict(
                    entry, chunked=True, rows=self.table_rows[group][label]
                )
            atomic_json(path, manifest)
            files[group] = path.relative_to(self.folder).as_posix()
            files[group + "_csv"] = files[group]
        summary["result_storage"] = dict(
            mode="stream",
            report_frames=self.frames,
            committed_chunks=self.parts,
            maximum_buffer_frames=self.maximum_buffer_frames,
            chunk_frames=self.chunk_frames,
            write_wall_s=self.write_wall_s,
            native_evidence_files=self.event_files,
        )
        self._status(status, error)
        record = dict(
            summary=self.design_summary,
            coupled=summary,
            metadata=dict(
                self.metadata,
                export_format="csv",
                csv_compression="gzip",
                result_storage="stream",
                duration_s=summary.get("duration_s", self.design_summary.get("duration_s")),
                time_step_s=summary.get("time_step_s", self.metadata.get("time_step_s")),
                complete=status == "COMPLETED" and not summary.get("terminated_early", False),
            ),
            files=files,
        )
        atomic_json(self.folder / "run_summary.json", record)
        self.closed = True
        return StreamedCoupledResults(network, summary, self.folder)


def _radial_reversals(folder, pipe_ids, ledger, *, times=None):
    """Read cancelled heat [J per direction] for a map or a report window.

    Recent streams record the same sparse events in the chunk index and
    the optional indicator CSV. Older streams can have just one source.
    A network total alone cannot detect a correction assigned to another
    pipe or report. Keep only events within the requested window.
    """
    indexed = {}
    expected = ledger.get("radial_reversal_rows")
    path = folder / "indicators" / "radial_reversals.csv"

    def store(events, t, name, amount, first, last):
        if (
            name not in pipe_ids
            or type(t) not in (int, float)
            or not math.isfinite(t)
            or t != int(t)
            or t <= 0
            or not first <= t <= last
            or type(amount) not in (int, float)
            or not math.isfinite(amount)
            or amount <= 0
        ):
            raise ValueError(f"Invalid radial reversal at {name}, {t} s.")
        if times is not None and t not in times:
            return
        report = events.setdefault(int(t), {})
        if name in report:
            raise ValueError(f"Repeated radial reversal at {name}, {t} s.")
        report[name] = amount

    # The map expects one report per second. Window reads also support
    # other report spacings and a shortened final reporting interval.
    frame = index_rows = 0
    with (folder / "chunks.jsonl").open(encoding="utf-8-sig") as stream:
        for line in stream:
            part = json.loads(line)
            if type(part.get("frames")) is not int or part["frames"] < 1:
                raise ValueError("Invalid report count in chunk index.")
            if times is None:
                first, last = frame, frame + part["frames"] - 1
            else:
                first, last = part["start_time_s"], part["end_time_s"]
            for t, name, amount in part.get("radial_reversals_J", ()):
                store(indexed, t, name, amount, first, last)
                index_rows += 1
            frame += part["frames"]

    if expected is not None and index_rows and index_rows != expected:
        raise ValueError("Radial reversal count differs between chunk index and indicators.")
    if not expected or not path.is_file():
        if expected and not index_rows:
            raise ValueError("Missing radial reversals in both chunk index and indicators.")
        return indexed

    recorded = {}
    last = frame - 1 if times is None else math.inf
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        if not {"time_s", "ID", "each_direction_J"}.issubset(rows.fieldnames or ()):
            raise ValueError("Missing columns in radial reversal records.")
        count = 0
        for row in rows:
            store(recorded, float(row["time_s"]), row["ID"], float(row["each_direction_J"]), 0, last)
            count += 1
    if count != expected:
        raise ValueError("Missing or repeated radial reversals in the indicator CSV.")
    if not index_rows:
        return recorded
    for t, pipes in indexed.items():
        other = recorded.pop(t, {})
        for name, amount in pipes.items():
            if not math.isclose(amount, other.get(name, 0), rel_tol=1e-12):
                raise ValueError(f"Chunk and indicator radial reversals differ at {name}, {t} s.")
        if len(pipes) != len(other):
            raise ValueError(f"Chunk and indicator radial reversals differ at {t} s.")
    if recorded:
        raise ValueError("Chunk and indicator radial reversals differ in this window.")
    return indexed


def _aligned_table(reader, name, times, group="results"):
    frame = reader.read(name, group)
    if name not in _DEVICE_HISTORIES and not frame.index.equals(times):
        raise ValueError(f"{name}: report times differ from the hydraulic reports.")
    return frame


def _physical_window(reader):
    """Restore hydraulic and temperature reports without reading heat or controls."""
    from wntr.sim.results import SimulationResults

    demand = reader.read("Node Demand (L_min)")
    times = demand.index
    if len(times) == 0:
        raise ValueError("No saved report frames fall within this time window.")

    def read(name):
        return _aligned_table(reader, name, times)

    result = SimulationResults()
    result.node = {
        "demand": demand / 60000,
        "pressure": read("Node Pressure (m)"),
        "head": read("Node Head (m)"),
    }
    result.link = {
        "flowrate": read("Link Flow (L_min)") / 60000,
        "velocity": read("Link Velocity (m_s)"),
        "status": read("Link Status"),
        "setting": read("FCV Setting (L_min)") / 60000,
    }
    temperatures = {
        k: read(label).to_dict("records")
        for k, label in [("nodes", "Node Temperature (C)"), ("links", "Link Temperature (C)")]
    }
    for key in reader.record.get("coupled", {}).get("wall_history", []):
        temperatures[key] = read(WALL_TABLES[key]).to_dict("records")
    return result, temperatures


def load_window(saved, start, end):
    from .coupled import CoupledResults

    if start is None or end is None:
        raise ValueError("Choose explicit start and end times for a coupled window.")
    record = _json_file(saved.storage_path / "run_summary.json")
    reader = _ResultReader(saved.storage_path, record, start, end)
    result, temperatures = _physical_window(reader)
    times = result.node["demand"].index

    ordinary = [n for n, p in saved.network.pipes() if p.thermal_kind == "pipe"]
    heaters = [n for n, p in saved.network.pipes() if p.thermal_kind == "heater"]
    heat = {n: {} for n in ordinary + heaters}
    for field, label, names in [
        ("heat_flow", "Radial Heat Flowrate (W)", ordinary),
        ("radial_heat_transferred", "Radial Heat Transferred (J)", ordinary),
        ("net_heat_change", "Net Heat Change in Pipes (J)", ordinary),
        ("heater_heat_added", "Heater Heat Added (J)", heaters),
    ]:
        table = _aligned_table(reader, label, times, "heat")
        for n in names:
            heat[n][field] = table[n].tolist()
    ledger = saved.storage_path / "indicators" / "indicator_summary.json"
    summary = json.loads(ledger.read_text(encoding="utf-8-sig")) if ledger.is_file() else {}
    events = _radial_reversals(saved.storage_path, set(ordinary), summary, times=times)
    for report_s, pipes in events.items():
        for name, amount in pipes.items():
            heat[name].setdefault("radial_reversals_J", {})[report_s] = amount
    for n in ordinary:
        cancelled = sum(heat[n].get("radial_reversals_J", {}).values())
        radial = np.asarray(heat[n]["radial_heat_transferred"])
        heat[n].update(
            sum_net=sum(heat[n]["net_heat_change"]),
            sum_pos=float(radial[radial >= 0].sum()) + cancelled,
            sum_neg=float(radial[radial < 0].sum()) - cancelled,
        )
    for n in heaters:
        heat[n]["sum_heater"] = sum(heat[n]["heater_heat_added"])
    streams = reader.read(_STREAM_HISTORY, optional=True)
    if streams.index.nlevels == 2:
        streams = streams.reset_index()
    summary = dict(
        saved.summary,
        duration_s=int(times[-1]),
        report_frames=len(times),
        loaded_window_s=[start, end],
        window_materialisation=True,
    )
    return CoupledResults(
        result,
        temperatures,
        _aligned_table(reader, "TMV History (SI)", times),
        _aligned_table(reader, "Pump History (SI)", times),
        heat,
        _aligned_table(reader, "Diagnostics (SI)", times),
        summary,
        saved.network,
        streams,
    )


def save_hydraulic_failure(error, folder):
    """Save the native report, network and solver diagnostics for a failed step."""
    folder = Path(folder)
    folder.mkdir(exist_ok=True, parents=True)
    files = {}
    for name, value in (
        ("hydraulic_failure.json", json.dumps(error.diagnostics, indent=2, allow_nan=False) + "\n"),
        ("hydraulic_failure.rpt", error.report_text),
        ("hydraulic_failure.inp", error.inp_text),
    ):
        (folder / name).write_text(value, encoding="utf-8")
        files[name] = str(folder / name)
    return files

# ==========================================================================
# Publish completed files
# ==========================================================================


def place_new(stage, targets):
    """Publish complete files only. Roll back this operation on a name collision."""
    published = []
    try:
        for target in targets:
            staged = stage / target.name
            if os.name == "nt":
                staged.rename(target)
            else:
                os.link(staged, target)
            published.append(target)
    except BaseException:
        for target in reversed(published):
            target.unlink(missing_ok=True)
        raise

# ==========================================================================
# Indexed results for maps and plots
# ==========================================================================


MAGIC = b"THPLOT1\n"
EPS = 2e-8 * 60000


def _require_index(ok, message):
    if not ok:
        raise ValueError(message)


def unpack_html(path):
    html = path if isinstance(path, bytes) else Path(path).read_bytes()

    def field(tag):
        match = re.search(rb'id="' + tag + rb'" type="application/octet-stream">([^<]+)</script>', html)
        _require_index(match, "Missing dashboard data. Check the HTML file.")
        return json.loads(gzip.decompress(base64.b64decode(match[1])))

    return field(b"model"), field(b"devices")


def _display_heaters(model):
    links = model["network"]["links"]
    heaters = list(model["network"].get("heaters", []))
    listed = {name for h in heaters for name in h["members"]}
    for item in links:
        if item["kind"] == "heater" and item["id"] not in listed and "__" not in item["id"]:
            heaters.append({"id": item["id"], "members": [item["id"]], "ports": [item["a"], item["b"]]})
    return heaters


WALL_KEYS = ("inner", "nowTWPE", "nowLR")


def row_layout(model, devices):
    links = model["network"]["links"]
    heaters = _display_heaters(model)
    pipe = np.array([i for i, x in enumerate(links) if x["kind"] == "pipe"], dtype=int)
    length = np.array([links[i]["length_m"] for i in pipe])[:, None]
    _require_index(np.all(length > 0), "Non-positive pipe length")
    by_id = {l["id"]: i for i, l in enumerate(links)}
    members = []
    for h in heaters:
        group = []
        for key in h["members"]:
            i = by_id[key]
            link = links[i]
            volume = math.pi * (link["diameter_mm"] / 2000) ** 2 * link["length_m"]
            group.append((i, link["a"] in h["ports"], link["b"] in h["ports"], volume))
        _require_index(group and sum(m[3] for m in group) > 0, "Invalid heater group")
        members.append(group)
    slices = {}
    height = 0
    for key, shape in model["descriptors"].items():
        slices[key] = slice(height, height + shape[0])
        height += shape[0]
    counts = {k: len(pipe) for k in ("temp", "flow", "velocity", "rw", "net")}
    counts.update({k: len(pipe) for k in WALL_KEYS if k in slices})
    counts.update({k: len(model["outlets"]) for k in ("nt", "demand", "pressure", "head")})
    counts.update({k: len(heaters) for k in ("hPower", "hEnergy", "hInlet", "hWater")})
    counts.update({k: len(devices["rows"][k]) for k in
                   ("pActual", "pRequest", "pState", "pReturn", "pDelta", "vFlow", "vRequest", "vState")})
    counts.update({k: len(devices["rows"][k]) for k in ("pPower", "pEnergy") if k in devices["rows"]})
    return height, slices, pipe, length, members, counts


def project(samples, meta, layout, start, dst):
    """Identical conventions to makeDisplaySeries, separateHeaters and loadDevices."""
    _, source, pipes, length, groups, counts = layout
    out = {}
    pos = 0
    for k, count in counts.items():
        out[k] = dst[pos:pos + count]
        pos += count
    for key in ("nt", "demand", "pressure", "head"):
        out[key][:] = samples[source[key]]
    for key in ("temp", "flow", "velocity", "net"):
        out[key][:] = samples[source[key]][pipes]
    for key in WALL_KEYS:
        if key in out:
            out[key][:] = samples[source[key]][pipes]
    np.abs(out["flow"], out=out["flow"])
    np.abs(out["velocity"], out=out["velocity"])
    still = out["flow"] <= EPS
    out["flow"][still] = 0
    out["velocity"][still] = 0
    out["rw"][:] = -samples[source["rj"]][pipes] / length
    out["net"] /= length
    widths = np.asarray(meta["details"].get("intervals", 1), dtype=float)
    out["net"] /= widths
    out["rw"] /= widths
    for j, group in enumerate(groups):
        added = np.zeros(dst.shape[1])
        incoming = np.zeros_like(added)
        temp = np.zeros_like(added)
        initial = volume = 0.0
        for i, a, b, size in group:
            q = samples[source["flow"]][i]
            if a:
                incoming += np.where(q > EPS, q, 0.0)
            if b:
                incoming += np.where(q < -EPS, -q, 0.0)
            temp += size * samples[source["temp"]][i]
            volume += size
            added += samples[source["heater"]][i]
            if meta["details"].get("heaterJ") is not None:
                initial += meta["details"]["heaterJ"][i]
        if not start:
            added[0] = 0
        out["hWater"][j] = temp / volume
        out["hInlet"][j] = incoming
        out["hPower"][j] = added / (1000 * widths)
        added[0] += initial
        out["hEnergy"][j] = np.cumsum(added) / 3600000
    for k in ("pActual", "pRequest", "pState", "pReturn", "pDelta", "vFlow", "vRequest", "vState", "pPower", "pEnergy"):
        if not counts.get(k):
            continue
        out[k][:] = meta["devices"]["rows"][k]
        if k in ("pActual", "vFlow"):
            np.abs(out[k], out=out[k])
            out[k][out[k] <= EPS] = 0
        if k in ("pState", "vState"):
            _require_index(np.isin(out[k], [0, 1, 2]).all(), "Unknown device state")
    if not start:
        # The interval rates have no preceding second at t=0.
        for k in ("rw", "net", "hPower"):
            out[k][:, 0] = 0
    _require_index(np.isfinite(dst).all(), "Non-finite display series")
    if not start:
        for k in ("rw", "net", "hPower"):
            out[k][:, 0] = np.nan


def encode_rows(matrix, dest, sizes):
    # Delta/XOR prediction is local to each trace and time tile.
    for i in range(0, len(matrix), 64):
        x = matrix[i:i + 64].view("<u8")
        words = x.copy()
        np.bitwise_xor(x[:, 1:], x[:, :-1], out=words[:, 1:])
        planes = words.view("u1").reshape(len(x), -1, 8).transpose(0, 2, 1).copy()
        for row in planes:
            write_piece(row, dest, sizes)


def tile_width(num, block):
    """Use complete report blocks, up to two hours and normally at most 240 MiB."""
    _require_index(num > 0 and 0 < block <= 7200, "Invalid plot dimensions")
    return block * max(1, min(7200 // block, (240 << 20) // (8 * num * block)))


# All offsets are slice numbers in physical order. Every slice starts with its
# checksum. This lets the direct exporter interleave map pages, exact traces and
# summaries without another pass through the input or a second temporary file.
MAP_WIDTH = 30
FINE, COARSE = 60, 360
BAND = np.dtype([("low", "<f8"), ("high", "<f8"), ("min_at", "<u2"),
                 ("max_at", "<u2"), ("flags", "u1")])


def write_piece(raw, stream, sizes):
    data = zlib.compress(raw, level=1, wbits=31)
    stream.write(hashlib.sha256(data).digest())
    stream.write(data)
    sizes.append(len(data) + 32)


def planes(matrix):
    words = np.ascontiguousarray(matrix, dtype="<f8").view("<u8")
    diff = words.copy()
    np.bitwise_xor(words[:, 1:], words[:, :-1], out=diff[:, 1:])
    return diff.view("u1").reshape(-1, 8).T.tobytes()


def write_maps(writer, values, dst, devices, details, start):
    """One layer per page. Signed speed follows the orientation of the flow.
    Radial pages also carry the two integrals just before the page starts.
    """
    _, src, pipe, _, _, counts = writer.layout
    n, width = len(pipe), dst.shape[1]
    put = writer.put
    writer.map_at.append(len(writer.sizes))
    flow = values[src["flow"]]
    if n:
        q = flow[pipe]
        signed = [dst[:n], np.copysign(dst[n:2*n], q), np.copysign(dst[2*n:3*n], q)]
        radial = values[src["rj"]][pipe]
        carry = np.array([details.get(k, np.zeros(n)) for k in ("gainJ", "lossJ")], dtype="<f8")
        _require_index(carry.shape == (2, n), "Invalid heat prefixes")
        ledger = {}
        for index, energy in details.get("cancelJ", ()):
            i, j = divmod(int(index), width)
            _require_index(0 <= i < n and float(index) == int(index) and math.isfinite(energy),
                    "Invalid heat correction")
            ledger.setdefault(j // MAP_WIDTH, []).append((i, j % MAP_WIDTH, energy))
        for left in range(0, width, MAP_WIDTH):
            right = min(left + MAP_WIDTH, width)
            for layer in signed:
                put(planes(layer[:, left:right]))
            raw = radial[:, left:right]
            corrections = ledger.get(left // MAP_WIDTH, ())
            extra = b"".join(struct.pack("<IId", *entry) for entry in corrections)
            put(planes(np.column_stack((carry.T, raw))) + extra)
            for key in WALL_KEYS:
                if key in counts:
                    put(planes(values[src[key]][pipe, left:right]))
            if right < width:
                for k, sign in enumerate((-1, 1)):
                    increments = np.maximum(0, sign * raw)
                    for i, col, v in corrections:
                        increments[i, col] += v
                    if not start and not left:
                        increments[:, 0] = 0
                    increments[:, 0] += carry[k]
                    carry[k] = np.add.accumulate(increments, axis=1)[:, -1]
    # Keep signed boundary and valve information separate. Both are on demand.
    if writer.boundaries:
        readings = np.empty((len(writer.boundaries)*2, width), dtype="<f8")
        for k, definition in enumerate(writer.boundaries):
            rate, volume = readings[2*k:2*k+2]
            rate.fill(0)
            for i, direction in definition["rows"]:
                rate += flow[i] * direction
            volume[0] = details["volumeL"][k]
            if width > 1:
                volume[1:] = rate[:-1] * np.asarray(details.get("following", [1] * width)[:-1]) / 60
                np.add.accumulate(volume, out=volume)
        put(planes(readings))
    if counts["vRequest"]:
        kit = dict(mixers=devices["mixers"], parts=devices["parts"],
                   rows={key: devices["rows"][key][:counts["vRequest"]]
                         for key in ("vFlow", "vState", "vRequest")})
        put(json.dumps(kit, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))


class Envelopes:
    """Bounded groups of per-series minute and six-minute extrema.

    Each bin retains the first occurrence of both extrema and all device
    states. Offsets count seconds from that bin's start, including in the last
    partial bin. A report that has no preceding interval is skipped.
    """

    def __init__(self, writer):
        self.writer = writer
        self.starts = []
        self.used = 0
        self.tail = None
        self.pending = None
        self.flags = []
        pos = 0
        for key, n in writer.layout[-1].items():
            if key in ("vState", "pState"):
                self.flags.extend(range(pos, pos+n))
            pos += n
        # At most 96 MiB in the minute buffer for normal-sized networks.
        bins = max(1, min(480, (96 << 20) // (writer.num * 6 * BAND.itemsize)))
        self.span = bins * COARSE

    def add(self, values, final):
        if self.tail is not None:
            take = min(FINE - self.tail.shape[1], values.shape[1])
            self.tail = np.column_stack((self.tail, values[:, :take]))
            values = values[:, take:]
            if self.tail.shape[1] == FINE or final:
                self.reduce(self.tail)
                self.tail = None
        split = values.shape[1] // FINE * FINE
        if split:
            self.reduce(values[:, :split])
        if values.shape[1] > split:
            if final:
                self.reduce(values[:, split:])
            else:
                self.tail = values[:, split:].copy()
        if final and self.used:
            self.flush()

    def reduce(self, matrix):
        if self.pending is None:
            columns = min(self.span // FINE, math.ceil(self.writer.n / FINE))
            self.pending = np.empty((self.writer.num, columns), dtype=BAND)
        while matrix.shape[1]:
            count = min(math.ceil(matrix.shape[1] / FINE), self.pending.shape[1] - self.used)
            part = matrix[:, :count*FINE]
            out = self.pending[:, self.used:self.used+count]
            for i in range(0, len(part), 128):
                v = part[i:i+128].reshape(len(part[i:i+128]), count, -1)
                dst = out[i:i+128]
                for field, offset, op, fill in (("low", "min_at", np.argmin, np.inf),
                                                ("high", "max_at", np.argmax, -np.inf)):
                    x = np.where(np.isnan(v), fill, v)
                    at = op(x, axis=-1)
                    dst[field] = np.take_along_axis(v, at[..., None], axis=-1)[..., 0]
                    dst[offset] = at
            out["flags"] = 0
            if self.flags:
                states = part[self.flags].reshape(len(self.flags), count, -1).astype("u1")
                out["flags"][self.flags] = np.bitwise_or.reduce(1 << states, axis=2)
            matrix = matrix[:, count*FINE:]
            self.used += count
            if self.used == self.pending.shape[1]:
                self.flush()

    def flush(self):
        w = self.writer
        self.starts.append(len(w.sizes))
        fine = self.pending[:, :self.used]
        coarse_count = (self.used + 5) // 6
        w.check_space((fine.size + coarse_count*w.num) * BAND.itemsize + w.num * 256)
        for row in fine:
            w.put(row.tobytes())
        for start in range(0, len(fine), 64):
            part = fine[start:start+64]
            padded = np.zeros((len(part), coarse_count*6), dtype=BAND)
            padded["low"] = np.inf
            padded["high"] = -np.inf
            padded[:, :self.used] = part
            grouped = padded.reshape(len(part), coarse_count, 6)
            coarse = np.empty(grouped.shape[:2], dtype=BAND)
            for field, offset, op, fill in (("low", "min_at", np.argmin, np.inf),
                                            ("high", "max_at", np.argmax, -np.inf)):
                v = grouped[field]
                idx = op(np.where(np.isnan(v), fill, v), axis=2)
                picked = np.take_along_axis(grouped, idx[..., None], axis=2)[..., 0]
                coarse[field] = picked[field]
                coarse[offset] = idx * FINE + picked[offset]
            coarse["flags"] = np.bitwise_or.reduce(grouped["flags"], axis=2)
            for row in coarse:
                w.put(row.tobytes())
        self.used = 0



class PlotWriter:
    """Write the map and plot index as dashboard blocks arrive.

    The caller owns the temporary binary stream. The working set holds one
    exact time tile and a bounded buffer of minute extrema.
    The final directory identifies the source run.
    """

    def __init__(self, stream, layout, n, block, *, reserve_bytes=0, boundaries=()):
        self.stream = stream
        self.layout = layout
        self.n = n
        self.block = block
        self.num = sum(layout[-1].values())
        self.tile = tile_width(self.num, block)
        self.reserve_bytes = reserve_bytes
        self.done = 0
        self.sizes = []
        self.boundaries = boundaries
        self.map_at = []
        self.raw_at = []
        self.bands = Envelopes(self)
        self.cost = {"raw": 0, "maps": 0, "summaries": 0}
        self.buffer = None
        _require_index(stream.tell() == 0, "Expected a fresh plot file")
        _require_index(self.num * math.ceil(n / self.tile) * 7 < (64 << 20),
                "Plot directory too large. Reduce the number of reports per dashboard.")
        stream.write(MAGIC)

    def put(self, raw):
        write_piece(raw, self.stream, self.sizes)

    def check_space(self, amount):
        if self.reserve_bytes is not None:
            directory = Path(self.stream.name).parent
            _require_index(shutil.disk_usage(directory).free > self.reserve_bytes + amount,
                    "Insufficient space for the next plot block.")

    def add(self, start, values, devices, details):
        count = min(self.block, self.n - self.done)
        _require_index(start == self.done and count > 0 and values.shape == (self.layout[0], count),
                "Plot input is out of sequence or has the wrong dimensions")
        pos = start % self.tile
        if pos == 0:
            width = min(self.tile, self.n - start)
            self.check_space(width * self.num * 8 + self.num * 256)
            self.buffer = np.empty((self.num, width), dtype="<f8")
        dst = self.buffer[:, pos:pos + count]
        project(values, {"devices": devices, "details": details}, self.layout, start, dst)
        self.check_space(values.nbytes + 1024**2)
        before = self.stream.tell()
        write_maps(self, values, dst, devices, details, start)
        self.cost["maps"] += self.stream.tell() - before
        self.done += count
        if pos + count == self.buffer.shape[1]:
            self.check_space(self.buffer.nbytes + self.num * 256)
            self.raw_at.append(len(self.sizes))
            before = self.stream.tell()
            encode_rows(self.buffer, self.stream, self.sizes)
            self.cost["raw"] += self.stream.tell() - before
            before = self.stream.tell()
            self.bands.add(self.buffer, self.done == self.n)
            self.cost["summaries"] += self.stream.tell() - before
            self.buffer = None
            return True
        return False

    def finish(self, *, source):
        _require_index(self.done == self.n and self.buffer is None and
                len(self.raw_at) == math.ceil(self.n / self.tile) and
                len(self.map_at) == math.ceil(self.n / self.block) and
                len(self.bands.starts) == math.ceil(self.n / self.bands.span),
                "Incomplete plot index")
        _require_index(re.fullmatch("[0-9a-f]{64}", source), "Invalid source identifier")
        desc = json.dumps(dict(format=2, n=self.n, tile=self.tile, counts=self.layout[-1],
                               raw=self.raw_at, maps=self.map_at, page=MAP_WIDTH,
                               boundaries=len(self.boundaries), block=self.block,
                               bands=self.bands.starts, span=self.bands.span,
                               source=source, sizes=self.sizes), separators=(",", ":")).encode("ascii")
        _require_index(len(desc) <= 64 * 1024**2, "Plot directory too large")
        self.check_space(len(desc) + 44)
        _require_index(self.stream.tell() == 8 + sum(self.sizes), "Incomplete slice data")
        self.directory_digest = hashlib.sha256(desc).hexdigest()
        tail = bytes.fromhex(self.directory_digest) + struct.pack("<I", len(desc)) + MAGIC
        dest = self.stream
        dest.write(desc)
        dest.write(tail)
        dest.flush()
        os.fsync(dest.fileno())
        dest.seek(0)
        _require_index(dest.read(8) == MAGIC, "Header verification failed")
        dest.seek(8 + sum(self.sizes))
        _require_index(dest.read(len(desc)) == desc and dest.read() == tail, "Index verification failed")
        return dest.tell()


def read_plot_directory(stream, model, devices):
    """Validate the trailer and resolve display row names without scanning data tiles."""
    _require_index(stream.read(8) == MAGIC, "Expected a .thplots file")
    size = stream.seek(0, os.SEEK_END)
    _require_index(size >= 52, "Missing plot directory")
    stream.seek(size - 44)
    digest, length, tag = struct.unpack("<32sI8s", stream.read(44))
    _require_index(tag == MAGIC and 0 < length <= min(64 << 20, size - 52), "Invalid plot directory")
    stream.seek(size - length - 44)
    payload = stream.read(length)
    _require_index(hashlib.sha256(payload).digest() == digest, "Damaged plot directory")
    info = json.loads(payload)
    history = model.get("history")
    _require_index(history, "This dashboard has no external history")
    source = history.get("source")
    _require_index(isinstance(source, str) and re.fullmatch("[0-9a-f]{64}", source)
            and info["format"] == 2 and info["source"] == source
            and history.get("indexDigest") == digest.hex()
            and info["n"] == math.ceil(model["surface"]["duration"] / model.get("reportStepS", 1)) + 1,
            "Plot file belongs to another history")
    num, tile = info["n"], info["tile"]
    _require_index(type(num) is int and type(tile) is int and num > 0 and 0 < tile <= 7200,
            "Invalid plot time range")
    counts = row_layout(model, devices)[-1]
    _require_index(info["counts"] == counts, "Mismatched series counts")
    names = {}
    pipes = [item["id"] for item in model["network"]["links"] if item["kind"] == "pipe"]
    heaters = [item["id"] for item in _display_heaters(model)]
    for key, count in info["counts"].items():
        if not count:
            continue
        if key in ("temp", "flow", "velocity", "rw", "net", *WALL_KEYS):
            labels = pipes
        elif key in ("nt", "demand", "pressure", "head"):
            labels = model["outlets"]
        elif key.startswith("h"):
            labels = heaters
        elif key.startswith("p"):
            labels = devices["pumpIds"]
        else:
            labels = devices["valveIds"][:count]
        _require_index(len(labels) == count and len(set(labels)) == count, "Unexpected element IDs")
        for name in labels:
            names[key, name] = len(names)
    sizes = info["sizes"]
    tiles = math.ceil(num / tile)
    count = len(names)
    raw = info["raw"]
    _require_index(len(raw) == tiles and info["block"] == history["block"] and
            info["boundaries"] == len(model["network"].get("heaterBoundaries", [])) and
            info["page"] == MAP_WIDTH and type(info["span"]) is int and
            0 < info["span"] <= 480*COARSE and info["span"] % COARSE == 0,
            "Invalid map or plot dimensions")
    _require_index(len(info["maps"]) == math.ceil(num / info["block"]) and
            len(info["bands"]) == math.ceil(num / info["span"]), "Missing pages")
    block = info["block"]
    ranges = [(p, count) for p in raw] + [(p, 2*count) for p in info["bands"]]
    extra = int(info["boundaries"] > 0) + int(counts["vRequest"] > 0)
    for j, p in enumerate(info["maps"]):
        pages = math.ceil(min(block, num-j*block) / MAP_WIDTH) if pipes else 0
        if pages or extra:
            stride = 4 + sum(k in counts for k in WALL_KEYS)
            ranges.append((p, stride*pages + extra))
    pos = 0
    for p, length_ in sorted(ranges):
        _require_index(type(p) is int and p == pos, "Unexpected slice order")
        pos += length_
    _require_index(pos == len(sizes), "Unexpected slice count")
    _require_index(all(type(s) is int and 32 < s for s in sizes)
            and sum(sizes) + length + 52 == size, "Invalid tile offsets")
    _require_index(all(s <= 8*tile + 8192 for p in raw for s in sizes[p:p+count]), "Invalid trace sizes")
    offsets = np.empty(len(sizes) + 1, dtype=np.int64)
    offsets[0] = 8
    np.cumsum(sizes, dtype=np.int64, out=offsets[1:])
    offsets[1:] += 8
    return names, offsets, num, tile, raw


def read_plot_series(dashboard, plots, series, *, start_s=0, end_s=None):
    """Read selected (variable, element ID) pairs over an inclusive range.

    Return a dictionary with these pairs as keys and NumPy arrays at the report interval
    in display units (pressure in kPa). Flows follow dashboard sign and
    low-flow conventions. At time zero interval-only rates are NaN.
    This reads the indexed file directly without reopening simulation chunks.
    """
    model, devices = unpack_html(dashboard)
    with Path(plots).open("rb") as stream:
        names, offsets, n, tile, raw_tiles = read_plot_directory(stream, model, devices)
        interval, duration = model.get("reportStepS", 1), int(model["surface"]["duration"])
        if end_s is None:
            end_s = duration
        _require_index(type(start_s) is int and type(end_s) is int and 0 <= start_s <= end_s <= duration,
                "Select a valid inclusive interval in whole seconds")
        start_s = math.ceil(start_s / interval)
        end_s = n - 1 if end_s == duration else end_s // interval
        pairs = list(dict.fromkeys(series))
        for pair in pairs:
            if pair not in names:
                raise KeyError(f"Unknown plot series {pair}")
        result = {pair: np.empty(end_s - start_s + 1) for pair in pairs}
        for j in range(start_s // tile, end_s // tile + 1):
            base = j * tile
            width = min(tile, n - base)
            left, right = max(base, start_s), min(base + width, end_s + 1)
            for pair in pairs:
                pos = raw_tiles[j] + names[pair]
                stream.seek(int(offsets[pos]))
                packed = stream.read(int(offsets[pos + 1] - offsets[pos]))
                _require_index(hashlib.sha256(packed[32:]).digest() == packed[:32], "Damaged plot tile")
                raw = gzip.decompress(packed[32:])
                _require_index(len(raw) == 8 * width, "Incomplete plot tile")
                words = np.frombuffer(raw, "u1").reshape(8, width).T.copy().view("<u8")[:, 0]
                np.bitwise_xor.accumulate(words, out=words)
                result[pair][left - start_s:right - start_s] = words.view("<f8")[left - base:right - base]
    return result
