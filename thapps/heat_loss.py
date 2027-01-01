"""Account for thermal energy and summarise radial exchange by model link."""

from __future__ import annotations

import json
import math
from pathlib import Path
from time import monotonic
from typing import Any

import numpy as np
import pandas as pd

from .results import _radial_reversals, data_directory, emit, stage

# ==========================================================================
# Heat balances and Excel tables
# ==========================================================================


def build_coupled_heat_loss_tables(run) -> dict[str, pd.DataFrame]:
    """Summarise the recorded heat at the report times of a run or window.

    Element metadata distinguishes storage from ordinary inter-tank pipes.
    Only the heater records supply heater input. Ordinary pipes can also
    exchange heat with the source boundary.
    """
    times = pd.Index(run.results.node["demand"].index, name="Time (s)")
    ordinary = [n for n, p in run.network.pipes() if p.thermal_kind == "pipe"]
    heaters = [n for n, p in run.network.pipes() if p.thermal_kind == "heater"]
    return _recorded_heat_tables(run.heat, times, ordinary, heaters)


def _recorded_heat_tables(records, times, ordinary, heaters):
    """Use the recorded energies once per report, including any short final interval."""

    def frame(field, names):
        values = {}
        for name in names:
            series = records[name].get(field, [])
            if len(series) != len(times) or not np.isfinite(series).all():
                raise ValueError(f"{name}: heat field {field} must match every report time.")
            values[name] = series
        return pd.DataFrame(values, index=times)

    radial_w = frame("heat_flow", ordinary)
    radial_j = frame("radial_heat_transferred", ordinary)
    net_j = frame("net_heat_change", ordinary)
    heater_j = frame("heater_heat_added", heaters)
    totals = pd.DataFrame(index=times)
    # A reversal within a reporting interval cancels the same amount
    # in each direction. Count it in the directional totals only.
    cancelled = pd.Series(0.0, index=times)
    for name in ordinary:
        for time, amount in records[name].get("radial_reversals_J", {}).items():
            cancelled.at[time] += amount
    totals["Pipes to room (J)"] = radial_j.clip(lower=0).sum(axis=1) + cancelled
    totals["Room to pipes (J)"] = -radial_j.clip(upper=0).sum(axis=1) + cancelled
    totals["Net radial out (J)"] = radial_j.sum(axis=1)
    totals["Net pipe heat exchange (J)"] = net_j.sum(axis=1)
    totals["Explicit heater input (J)"] = heater_j.sum(axis=1)
    summary = pd.DataFrame({"Metric": totals.columns, "Total (kJ)": totals.sum().to_numpy() / 1000})
    return {
        "Heat Loss Summary (kJ)": summary,
        "Aggregated Heat Transferred (J)": totals,
        "Radial Heat Flowrate (W)": radial_w,
        "Radial Heat Transferred (J)": radial_j,
        "Net Heat Change in Pipes (J)": net_j,
        "Heater Heat Added (J)": heater_j,
    }


def build_heat_loss_tables(
    q_dics: dict[str, dict[str, Any]],
    duration: int,
    time_step: int,
) -> dict[str, pd.DataFrame]:
    """Summarise a complete heat dictionary from time zero.

    Supply the duration and report interval in seconds. Current records
    include time zero. For older interval-only records, both energy series
    omit the initial zero and the power series includes it. A heater must
    have explicit heater_heat_added records.

    For coupled runs and windows prefer ``build_coupled_heat_loss_tables``,
    which uses the saved timestamps. Both interfaces return the same tables.
    """
    from .inputs import _seconds

    duration = _seconds(duration, "duration", allow_zero=True)
    time_step = _seconds(time_step, "time_step")
    times = pd.Index(np.append(np.arange(0, duration, time_step), duration), name="Time (s)")
    records = {}
    ordinary, heaters = [], []
    for name, row in q_dics.items():
        kind = row.get("element_type", "heater" if "heater_heat_added" in row else "pipe")
        if kind == "heater":
            heaters.append(name)
        elif kind == "pipe":
            if "heater_heat_added" in row:
                raise ValueError(f"{name}: heater input is attached to an ordinary pipe.")
            ordinary.append(name)
            # Older dictionaries stored one power per report but only one
            # energy per interval. Current records already include time zero.
            fields = ("radial_heat_transferred", "net_heat_change")
            if all(key in row and len(row[key]) == len(times) - 1 for key in fields):
                # Two truncated current series can have the same shape.
                # Check the interval energies against the recorded powers
                # before assigning an end time to each value.
                power = row.get("heat_flow", ())
                if len(power) != len(times) or not np.allclose(
                    row["radial_heat_transferred"], np.asarray(power)[1:] * np.diff(times),
                    rtol=1e-10, atol=1e-12,
                ):
                    raise ValueError(f"{name}: interval energies do not match the power records.")
                row = dict(row)
                for key in fields:
                    row[key] = [0.0, *row[key]]
            for time, amount in row.get("radial_reversals_J", {}).items():
                if time not in times or time <= 0 or not math.isfinite(amount) or amount <= 0:
                    raise ValueError(f"{name}: invalid radial reversal at {time} s.")
        else:
            continue
        records[name] = row
    return _recorded_heat_tables(records, times, ordinary, heaters)


def export_heat_loss_tables(
    tables: dict[str, pd.DataFrame],
    network_name: str,
    output_dir: str | Path = ".",
    *,
    note=None,
) -> Path:
    """Export prebuilt heat-loss result tables to an Excel workbook."""
    output_path = Path(output_dir) / f"heat_loss_{network_name}.xlsx"

    with stage(note, f"EXPORT: Writing {output_path.name}"):
        with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
            for i, (sheet_name, df) in enumerate(tables.items(), 1):
                with stage(
                    note,
                    f"EXPORT: Heat worksheet {i}/{len(tables)} '{sheet_name}' ({len(df)} rows x {len(df.columns)} columns)",
                ):
                    df.to_excel(writer, sheet_name=sheet_name)
            emit(note, f"EXPORT: Saving/compressing {output_path.name}; please wait...")

    return output_path


def export_heat_loss_results(
    q_dics,
    network_name: str,
    duration: int,
    time_step: int,
    output_dir: str | Path = ".",
) -> Path:
    """Write a workbook from a complete heat dictionary starting at time zero."""
    tables = build_heat_loss_tables(
        q_dics=q_dics,
        duration=duration,
        time_step=time_step,
    )

    return export_heat_loss_tables(
        tables=tables,
        network_name=network_name,
        output_dir=output_dir,
    )


# ==========================================================================
# Cumulative and peak radial heat exchange per link
# ==========================================================================

ENERGY = "Radial Heat Transferred (J)"
J_PER_KWH = 3_600_000


def _read_metadata(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _relative_file(parent, relative):
    path = (parent / relative).resolve()
    if not path.is_relative_to(parent.resolve()):
        raise ValueError(f"Saved output path leaves its directory: {relative}")
    return path


def _read_energy(run, part, frames, expected):
    manifest = _relative_file(run, part["heat"])
    table = _read_metadata(manifest)["tables"][ENERGY]
    path = _relative_file(manifest.parent, table["file"])
    df = pd.read_csv(path, index_col=0, dtype=np.float64)
    if (
        df.index.name not in ("Time (s)", "time_s", "_index_0")
        or len(df) != frames
        or table["rows"] != frames
        or len(df.columns) != len(expected)
        or set(df.columns) != set(expected)
    ):
        raise ValueError(f"Unexpected radial energy rows or link IDs: {path}")
    return df


def reduce_radial(run, label, lengths, duration, *, note=print, verify_indicators=True):
    """Summarise report-interval heat records without loading a complete time series.

    Parameters
    ----------
    run : pathlib.Path
        Folder containing a completed stream.
    label : str
        Progress label.
    lengths : dict
        Internal link IDs mapped to positive lengths [m].
    duration : int
        Expected duration [s].
    note : callable or None
        Optional progress callback.
    verify_indicators : bool
        Compare totals with the indicator summary when available.

    Returns
    -------
    pandas.DataFrame
        Energy [J, kWh/m], peak power [W, W/m] and times [s] by link.
    """
    run = data_directory(run)
    stream = _read_metadata(run / "stream_status.json")
    summary = _read_metadata(run / "run_summary.json")["metadata"]
    step = summary["time_step_s"]
    if not (step == int(step) and step >= 1 and duration == int(duration) and duration > 0):
        raise ValueError(f"{label}: expected positive whole-second report times.")
    total = math.ceil(duration / step) + 1
    if (stream["status"], stream["report_frames"], stream["last_report_time_s"],
        stream["pending_chunk"], summary["duration_s"], summary["complete"]) != (
            "COMPLETED", total, duration, None, duration, True):
        raise ValueError(f"{label}: expected completed reports on the specified grid.")
    summary_path = run / "indicators" / "indicator_summary.json"
    ledger = _read_metadata(summary_path) if verify_indicators or summary_path.is_file() else {}
    expected = ledger if verify_indicators else None
    # Recover the amount cancelled in each direction once, even when
    # both the chunk index and the indicator CSV contain it.
    positions = {key: i for i, key in enumerate(lengths)}
    corrections = _radial_reversals(run, positions, ledger)
    ids = tuple(lengths)
    index = np.arange(len(ids))
    length = np.asarray([lengths[k] for k in ids])
    if not (np.isfinite(length).all() and np.all(length > 0)):
        raise ValueError(f"{label}: missing or nonpositive pipe length.")
    q_in, q_out, peak_in, peak_out, peak_gross = np.zeros((5, len(ids)))
    last_in, last_out, t_peak_in, t_peak_out, t_peak_gross = np.zeros((5, len(ids)), dtype=np.int64)
    n = count = 0
    started = last_report = monotonic()
    emit(note, f"{label}: reading saved radial heat chunks")
    pipe_ids = set(ids)
    with (run / "chunks.jsonl").open(encoding="utf-8-sig") as file:
        for n, line in enumerate(file, 1):
            part = json.loads(line)
            frames = part["frames"]
            if not isinstance(frames, int) or not 1 <= frames <= stream["chunk_frames"]:
                raise ValueError(f"{label}: invalid report count in chunk {n}.")
            df = _read_energy(run, part, frames, pipe_ids)
            ts = np.minimum(np.arange(count, count + frames, dtype=np.int64) * int(step), int(duration))
            dt = np.diff(ts, prepend=max(0, (count - 1) * int(step)))
            if count == 0:
                dt[0] = 1  # zero-energy initial state
            if np.any(dt <= 0):
                raise ValueError(f"{label}: more rows than the selected report grid.")
            if not np.array_equal(df.index.to_numpy(), ts):
                raise ValueError(f"{label}: missing, repeated or misaligned report at {count} s.")
            e = df.loc[:, ids].to_numpy(copy=False)
            if not np.isfinite(e).all() or (count == 0 and np.any(e[0] != 0.0)):
                raise ValueError(f"{label}: invalid radial energies at {count} s.")
            gain, loss = np.maximum(-e, 0), np.maximum(e, 0)
            if corrections:
                for row, t in enumerate(ts):
                    for name, amount in corrections.pop(t, {}).items():
                        j = positions[name]
                        gain[row, j] += amount
                        loss[row, j] += amount
            q_in += gain.sum(axis=0)
            q_out += loss.sum(axis=0)
            last_in = np.maximum(last_in, np.max(np.where(gain > 0, ts[:, None], 0), axis=0))
            last_out = np.maximum(last_out, np.max(np.where(loss > 0, ts[:, None], 0), axis=0))
            # The last interval may be shorter. Keep the first tied power peak.
            if step != 1:
                gain = gain / dt[:, None]
                loss = loss / dt[:, None]
            for data, peak, stamp in (
                (gain, peak_in, t_peak_in),
                (loss, peak_out, t_peak_out),
                (gain + loss, peak_gross, t_peak_gross),
            ):
                ix = np.argmax(data, axis=0)
                value = data[ix, index]
                hit = value > peak
                peak[hit], stamp[hit] = value[hit], ts[ix[hit]]
            count += frames
            now = monotonic()
            if now - last_report >= 30 or count == total:
                rate = count / max(now - started, 0.01)
                eta = max(0, total - count) / rate / 60
                emit(
                    note,
                    f"{label}: {count:,}/{total:,} reports ({100 * count / total:.1f}%), ETA {eta:.1f} min",
                )
                last_report = now
    if corrections or count != total or n != stream["committed_chunks"]:
        raise ValueError(f"{label}: incomplete chunk index ({count} reports in {n} chunks).")
    energy = {"Q_in": q_in, "Q_out": q_out, "Q_gross": q_in + q_out}
    peaks = {
        "peak_gain": peak_in,
        "peak_loss": peak_out,
        "peak_gross": peak_gross,
    }

    for key, values in energy.items():
        if expected is None:
            break
        want = float(expected[key.replace("Q_", "Q_r_", 1) + "_J"])
        actual = float(values.sum())

        if not math.isclose(actual, want, rel_tol=1e-9, abs_tol=0.05):
            raise ValueError(
                f"{label}: reconstructed {key} differs from the indicator ledger by {actual - want:.6g} J."
            )

    def stamp(a):
        return pd.array([int(t) if t else None for t in a], dtype="Int64")

    result = pd.DataFrame({"length_m": length}, index=pd.Index(ids, name="ID"))
    for key, values in energy.items():
        result[key + "_J"] = values
        result[key + "_kWh_per_m"] = values / (J_PER_KWH * length)
    for key, values in peaks.items():
        result[key + "_W"] = values
        result[key + "_W_per_m"] = values / length
    for key, values in {
        "Q_in_last_gain_s": last_in,
        "Q_out_last_loss_s": last_out,
        "Q_gross_last_exchange_s": np.maximum(last_in, last_out),
        "peak_gain_time_s": t_peak_in,
        "peak_loss_time_s": t_peak_out,
        "peak_gross_time_s": t_peak_gross,
    }.items():
        result[key] = stamp(values)
    return result


def save_radial(folder, label, lengths, duration, *, note=print):
    """Compute interval-corrected per-pipe totals and peaks before building the viewer."""
    from .results import place_new
    from tempfile import TemporaryDirectory
    folder = data_directory(folder)
    ledger = (folder / "indicators" / "indicator_summary.json").is_file()
    rows = reduce_radial(folder, label, lengths, duration, note=note, verify_indicators=ledger)
    target = folder / "radial_energy.csv"
    with TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp)
        rows.to_csv(stage / target.name, encoding="utf-8-sig")
        place_new(stage, [target])
    emit(note, f"Radial heat · {len(rows)} pipes · {target.name}")
    return rows
