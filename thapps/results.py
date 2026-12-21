"""Collect results, export tables and read time windows from streamed chunks."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import math
import os
import re
import time
from contextlib import contextmanager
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
            if compression:
                with gzip.open(
                    directory / filename,
                    "wt",
                    encoding="utf-8",
                    newline="",
                    compresslevel=1,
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


class _ResultReader:
    """Share the selected chunk ranges and metadata for one read operation."""

    def __init__(self, folder, record, start, end):
        for bound in (start, end):
            if bound is not None and (not math.isfinite(bound) or bound < 0):
                raise ValueError("Choose finite nonnegative time limits.")
        if start is not None and end is not None and end < start:
            raise ValueError("The end of the time window must be at or after its start.")
        self.folder = Path(folder).resolve()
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
    if run.tmv_streams is not None and not run.tmv_streams.empty:
        tables[_STREAM_HISTORY] = run.tmv_streams.set_index(["start_time_s", "name"])
    return tables


def _json_default(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(f"Cannot serialise {type(value).__name__}.")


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
        if output_dir.resolve() != run.storage_path:
            raise ValueError("Streamed export must use its existing result folder.")
        path = output_dir / "run_summary.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["metadata"].update(metadata or {})
        record["metadata"].update(
            export_format="csv", csv_compression="gzip", result_storage="stream"
        )
        atomic_json(path, record)
        emit(note, f"EXPORT: Streamed results and summary are complete in {output_dir}.")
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
    ):
        if isinstance(chunk_frames, bool) or not isinstance(chunk_frames, int) or chunk_frames < 1:
            raise ValueError("chunk_frames must be a positive integer.")
        self.folder = Path(folder).resolve()
        self.folder.mkdir(parents=True, exist_ok=False)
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
