"""Explore network results with interactive plots and self-contained HTML maps."""

from __future__ import annotations

import argparse
import base64
import gzip
from collections import defaultdict
from tempfile import TemporaryDirectory
import csv
import hashlib
import json
import math
import webbrowser
from dataclasses import dataclass
from html import escape as escape_html
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from .results import KPA_PER_METRE, read_result_table

if TYPE_CHECKING:
    from dash import Dash

# ==========================================================================
# Network and time-series figures
# ==========================================================================


def get_rgb(
    temp: float,
) -> str:
    """
    Map temperature to an RGB colour string for Plotly.

    Parameters
    ----------
    temp : float
        Temperature value [°C].

    Returns
    -------
    str
        RGB colour string in Plotly format.
    """
    if not math.isfinite(temp):
        raise ValueError("A plotted temperature must be finite.")
    t_min = 0.0
    t_max = 100.0

    ratio = (temp - t_min) / (t_max - t_min)
    ratio = max(0.0, min(1.0, ratio))

    r = int(255 * ratio)
    g = 0
    b = int(255 * (1.0 - ratio))

    return f"rgb({r},{g},{b})"


def seconds_to_clock(
    secs: int,
    include_day: bool,
) -> str:
    """
    Convert a time value in seconds to a clock-style label.

    Parameters
    ----------
    secs : int
        Time in seconds.
    include_day : bool
        Whether to append the day number to the label.

    Returns
    -------
    str
        Time formatted as HH:MM:SS, optionally including the day number.

    Notes
    -----
    When `include_day` is True, the output is formatted as:
    'HH:MM:SS (Day N)'.
    """
    days, remainder = divmod(int(secs), 86400) if include_day else (0, int(secs))
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    clock = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{clock} (Day {days + 1})" if include_day else clock


def get_plot_time_marks(slider_range: int) -> dict:
    """Return up to seven labelled times for the dashboard slider."""
    if slider_range <= 0:
        return {0: {"label": "00:00:00"}}
    times = sorted(set(int(t) for t in np.linspace(0, slider_range, 7)))
    return {t: {"label": seconds_to_clock(t, False)} for t in times}


def _prepare_plot_options(opt: dict) -> dict:
    options = {
        "elem_to_plot_2": opt.get("elem_to_plot_2", "Link"),
        "var_to_plot_1": opt.get("var_to_plot_1", "Temperature").lower(),
        "var_to_plot_2": opt.get("var_to_plot_2", "Temperature").lower(),
        "sim_to_plot_1": opt["sim_to_plot_1"],
        "sim_to_plot_2": opt.get("sim_to_plot_2", []),
        "obj_to_plot_2": opt["obj_to_plot_2"],
    }
    if options["var_to_plot_1"] not in {"temperature", "demand", "pressure"}:
        raise ValueError("Node summary variable must be Temperature, Demand or Pressure.")
    if options["elem_to_plot_2"] not in {"Node", "Link"}:
        raise ValueError("Select Node or Link.")
    available = (
        {"temperature", "demand", "pressure"}
        if options["elem_to_plot_2"] == "Node"
        else {"temperature", "flow"}
    )
    if options["var_to_plot_2"] not in available:
        raise ValueError("The selected variable is unavailable for this element type.")
    return options


def _check_report_times(times):
    """Reject missing or ambiguous time coordinates before pairing reports."""
    if (
        not len(times)
        or not times.is_unique
        or not times.is_monotonic_increasing
        or not pd.api.types.is_numeric_dtype(times)
        or not np.isfinite(times.to_numpy()).all()
        or times[0] < 0
    ):
        raise ValueError("Expected unique, increasing, nonnegative report times in seconds.")


def _report_times(result):
    res = result["results"]
    times = res.node["demand"].index
    _check_report_times(times)
    for table in (res.node["pressure"], res.link["flowrate"]):
        if not table.index.equals(times):
            raise ValueError("Demand, pressure and flow must use the same report times.")
    for kind in ("nodes", "links"):
        if len(result["temperatures"][kind]) != len(times):
            raise ValueError("Hydraulic and temperature histories must use matching report frames.")
    return times


def _prepare_result_timeslice(result: dict, t: int, time_step: int) -> dict:
    """Select the last report at or before t, within the saved time window."""
    res = result["results"]
    demands = res.node["demand"]
    times = _report_times(result)
    if not math.isfinite(t) or not times[0] <= t <= times[-1]:
        raise ValueError("The requested time lies outside the saved report window.")
    # A shortened last step means the frame number cannot be inferred from time_step.
    frame = int(times.searchsorted(t, side="right")) - 1
    time = times[frame]
    node_temps = result["temperatures"]["nodes"]
    link_temps = result["temperatures"]["links"]
    return {
        "time": time,
        "times": times,
        "fixture_ids": result.get("fixture_ids"),
        "zero": result.get("zero_flow_tolerance_m3_s", 2e-8),
        "demands": demands,
        "pressures": res.node["pressure"],
        "flows": res.link["flowrate"],
        "node_temps": node_temps,
        "link_temps": link_temps,
        "node_demands_at_time": demands.loc[time] * 60000,
        "node_pressures_at_time": res.node["pressure"].loc[time],
        "flow_at_time": res.link["flowrate"].loc[time],
        "node_temps_at_time": node_temps[frame],
        "link_temps_at_time": link_temps[frame],
    }


def _display_z(node):
    """Virtual sources carry the inlet elevation. Real reservoirs use the free surface."""
    return node["elevation"] if "elevation" in node else node["base_head"]


def _fixture_names(nodes, timeslice):
    # A workbook can request flow at a junction with zero INP base demand,
    # or keep an entire outlet idle. Older WNTR results lack these IDs.
    ids = timeslice["fixture_ids"]
    if ids is not None:
        return set(ids)
    return {
        n["name"]
        for n in nodes
        if n["node_type"] == "Junction"
        and any(d["base_val"] != 0 for d in n["demand_timeseries_list"])
    }


def _build_node_plot_data(node_dics: list, timeslice: dict) -> dict:
    """Build node markers without using water-quality result fields."""
    fields = [
        "n_labels",
        "n_colors",
        "n_symbols",
        "n_sizes",
        "n_annotations",
        "n_plot",
        "n_plot_colors",
        "n_plot_symbols",
        "n_plot_annotations",
        "Xn",
        "Yn",
        "Zn",
    ]
    out = {field: [] for field in fields}
    fixtures = _fixture_names(node_dics, timeslice)
    for node in node_dics:
        name = node["name"]
        kind = node["node_type"]
        temperature = timeslice["node_temps_at_time"][name]
        x, y = node["coordinates"]
        z = _display_z(node)
        demand = float(timeslice["node_demands_at_time"][name])
        label = f"Node {name}<br>T = {temperature:.2f} °C"
        symbol = "circle" if kind == "Junction" else "square"
        color = get_rgb(temperature)
        size = 8 if kind != "Junction" else 2
        is_demand = kind == "Junction" and name in fixtures
        if is_demand:
            label += f"<br>q = {demand:.3f} L/min"
            size = 8
            zero = timeslice["zero"] * 60000
            color = "blue" if demand > zero else ("magenta" if demand < -zero else "cyan")
        if kind == "Reservoir":
            label += f"<br>Base head = {node['base_head']:.3f} m"
        else:
            label += f"<br>Pressure head = {timeslice['node_pressures_at_time'][name]:.3f} m"
        if is_demand or kind == "Tank":
            out["n_plot"].append(name)
            out["n_plot_colors"].append(color)
            out["n_plot_symbols"].append(symbol)
            out["n_plot_annotations"].append(label)
        out["n_labels"].append(label)
        out["n_colors"].append(color)
        out["n_symbols"].append(symbol)
        out["n_sizes"].append(size)
        if size > 2:
            out["n_annotations"].append(
                dict(
                    showarrow=False,
                    x=x,
                    y=y,
                    z=z,
                    text=name,
                    xanchor="left",
                    xshift=10,
                    opacity=0.7,
                )
            )
        out["Xn"].append(x)
        out["Yn"].append(y)
        out["Zn"].append(z)
    return out


def _pipe_points(start, end, vertices):
    """Interpolate unmeasured vertex elevations along the drawn plan distance."""
    if not vertices:
        return [start, end]
    plan = [start[:2], *vertices, end[:2]]
    distances = [0.0]
    for a, b in zip(plan, plan[1:]):
        distances.append(distances[-1] + math.dist(a, b))
    points = [start]
    for i, (x, y) in enumerate(vertices, 1):
        fraction = distances[i] / distances[-1] if distances[-1] else i / (len(plan) - 1)
        points.append([x, y, start[2] + fraction * (end[2] - start[2])])
    return [*points, end]


def _build_link_plot_data(link_dics: list, node_dics: list, timeslice: dict) -> dict:
    """Group equal colours for drawing and retain each link's hover label."""
    nodes = {n["name"]: [*n["coordinates"], _display_z(n)] for n in node_dics}
    groups = {}
    for link in link_dics:
        name = link["name"]
        temperature = timeslice["link_temps_at_time"][name]
        points = _pipe_points(
            nodes[link["start_node_name"]], nodes[link["end_node_name"]], link.get("vertices", [])
        )
        flow = timeslice["flow_at_time"][name] * 60000
        label = f"Link {name}<br>T = {temperature:.2f} °C<br>q = {flow:.3f} L/min"
        diameter = link.get("diameter")
        if isinstance(diameter, (int, float)):
            label += f"<br>Internal diameter = {diameter * 1000:.2f} mm"
        group = groups.setdefault(get_rgb(temperature), dict(x=[], y=[], z=[], text=[]))
        for axis, values in zip(("x", "y", "z"), zip(*points)):
            group[axis].extend((*values, None))
        group["text"].extend([label] * len(points) + [None])
    return groups


def _node_series(timeslice: dict, name: str, variable: str):
    if variable == "temperature":
        return pd.Series([row[name] for row in timeslice["node_temps"]], index=timeslice["times"])
    if variable == "demand":
        return timeslice["demands"][name] * 60000
    return timeslice["pressures"][name]


def _variable_axis(variable: str) -> str:
    return {
        "temperature": "Temperature (°C)",
        "demand": "Demand (L/min)",
        "pressure": "Pressure head (m)",
        "flow": "Flow (L/min)",
    }[variable]


def _build_line_plot_data(plot_opts: dict, timeslice: dict, nodes: list, obj_to_plot_2: str):
    element = plot_opts["elem_to_plot_2"]
    variable = plot_opts["var_to_plot_2"]
    if element == "Node":
        if obj_to_plot_2 == "SUM OF ALL":
            if variable != "demand":
                raise ValueError("Only demand can be summed across nodes.")
            names = sorted(_fixture_names(nodes, timeslice))
            values = timeslice["demands"][names].sum(axis=1) * 60000
        else:
            values = _node_series(timeslice, obj_to_plot_2, variable)
    elif variable == "flow":
        values = timeslice["flows"][obj_to_plot_2] * 60000
    else:
        values = [row[obj_to_plot_2] for row in timeslice["link_temps"]]
    return values


def _build_max_node_summary(plot_opts: dict, timeslice: dict, node_plot_data: dict) -> dict:
    out = {"max_values": [], "max_labels": [], "current": []}
    variable = plot_opts["var_to_plot_1"]
    for name in node_plot_data["n_plot"]:
        series = _node_series(timeslice, name, variable)
        time = series.idxmax()
        value = float(series.loc[time])
        out["max_values"].append(value)
        out["current"].append(series.loc[timeslice["time"]])
        out["max_labels"].append(
            f"Node {name}<br>Window maximum {_variable_axis(variable)} = {value:.3f}<br>t = {time} s"
        )
    return out


def _initialise_network_figure(node_annotations: list):
    """
    Initialise the combined 3D-network and summary-scatter figure.

    Parameters
    ----------
    node_annotations : list
        Plotly annotation dictionaries for node labels.

    Returns
    -------
    plotly.graph_objects.Figure
        Initialised subplot figure.
    """
    axis = dict(
        showbackground=False,
        showline=False,
        zeroline=False,
        showgrid=False,
        showticklabels=False,
        title="",
    )

    layout = go.Layout(
        uirevision="true",
        height=540,
        template="plotly_white",
        margin=dict(l=35, r=35, t=70, b=65),
        showlegend=False,
        scene=dict(
            xaxis=dict(axis),
            yaxis=dict(axis),
            zaxis=dict(axis),
            annotations=node_annotations,
            aspectmode="data",
            camera=dict(eye=dict(x=1.7, y=1.7, z=1.7), projection=dict(type="orthographic")),
        ),
    )

    fig = make_subplots(
        rows=1,
        cols=2,
        column_widths=[0.4, 0.6],
        row_heights=[1],
        specs=[[{"type": "scene"}, {"type": "xy"}]],
    )

    fig.update_layout(layout)
    return fig


def _add_network_traces(fig1, link_plot_data: dict, node_plot_data: dict) -> None:
    """
    Add 3D link and node traces to the network figure.

    Parameters
    ----------
    fig1 : plotly.graph_objects.Figure
        Target figure.
    link_plot_data : dict
        Link plotting data.
    node_plot_data : dict
        Node plotting data.
    """
    for color, group in link_plot_data.items():
        fig1.add_trace(
            go.Scatter3d(
                **group,
                mode="lines",
                line=dict(color=color, width=5),
                connectgaps=False,
                hoverinfo="text",
            ),
            row=1,
            col=1,
        )

    Xn = node_plot_data["Xn"]
    Yn = node_plot_data["Yn"]
    Zn = node_plot_data["Zn"]
    n_symbols = node_plot_data["n_symbols"]
    n_sizes = node_plot_data["n_sizes"]
    n_colors = node_plot_data["n_colors"]
    n_labels = node_plot_data["n_labels"]

    fig1.add_trace(
        go.Scatter3d(
            x=Xn,
            y=Yn,
            z=Zn,
            mode="markers",
            name="nodes",
            marker=dict(
                symbol=n_symbols,
                size=n_sizes,
                color=n_colors,
                colorscale="Viridis",
                line=dict(color="rgb(50,50,50)", width=0.5),
            ),
            text=n_labels,
            hoverinfo="text",
        ),
        row=1,
        col=1,
    )


def _add_summary_scatter(fig1, plot_opts: dict, node_plot_data: dict, max_data: dict) -> None:
    names = node_plot_data["n_plot"]
    variable = plot_opts["var_to_plot_1"]
    for values, color, label, hover in [
        (
            max_data["current"],
            node_plot_data["n_plot_colors"],
            "Current",
            node_plot_data["n_plot_annotations"],
        ),
        (max_data["max_values"], "lightgray", "Maximum", max_data["max_labels"]),
    ]:
        fig1.add_trace(
            go.Scatter(
                x=names,
                y=values,
                mode="markers",
                name=label,
                marker=dict(symbol=node_plot_data["n_plot_symbols"], size=8, color=color),
                text=hover,
                hoverinfo="text",
            ),
            row=1,
            col=2,
        )
    fig1.update_yaxes(title_text=_variable_axis(variable), row=1, col=2)


def _initialise_line_figure(title1: str, title2: str, y_axis: str):
    """
    Initialise the secondary time-series figure.

    Parameters
    ----------
    title1 : str
        Variable name shown in the title.
    title2 : str
        Object description shown in the title.
    y_axis : str
        Y-axis title.

    Returns
    -------
    plotly.graph_objects.Figure
        Initialised line figure.
    """
    fig = go.Figure()
    fig.update_layout(
        title=f"{title1.capitalize()} at {title2}",
        xaxis_title="Simulation time (s)",
        yaxis_title=y_axis,
        legend_title="Simulation",
        template="plotly_white",
    )
    return fig


def _network_figure(data, result, t, options, time_step):
    frame = _prepare_result_timeslice(result, t, time_step)
    nodes = _build_node_plot_data(data["nodes"], frame)
    links = _build_link_plot_data(data["links"], data["nodes"], frame)
    fig = _initialise_network_figure(nodes["n_annotations"])
    _add_network_traces(fig, links, nodes)
    maxima = _build_max_node_summary(options, frame, nodes)
    _add_summary_scatter(fig, options, nodes, maxima)
    fig.update_layout(title_text=f"{result['legend']} · t = {frame['time']} s")
    return fig


def _line_figure(data, results, options, time_step):
    element, obj = options["elem_to_plot_2"], options["obj_to_plot_2"]
    variable = options["var_to_plot_2"]
    fig = _initialise_line_figure(variable, f"{element.lower()} {obj}", _variable_axis(variable))
    for result in results:
        if result["legend"] not in options["sim_to_plot_2"]:
            continue
        start = _report_times(result)[0]
        frame = _prepare_result_timeslice(result, start, time_step)
        values = _build_line_plot_data(options, frame, data["nodes"], obj)
        fig.add_trace(
            go.Scatter(
                x=frame["times"],
                y=values,
                name=result["legend"],
                mode="markers" if len(values) == 1 else "lines",
            )
        )
    return fig


def _by_legend(results):
    lookup = {r["legend"]: r for r in results}
    if not lookup or len(lookup) != len(results):
        raise ValueError("Results need at least one unique simulation label.")
    return lookup


def draw_network_fig(data: dict, res_dic: list, t: int, opt: dict, time_step: int):
    """Plot a network report and time series against actual elapsed seconds.

    Each result has a legend, WNTR results in SI units and node and link
    temperature records. The network shows the last available report at or
    before the requested time. Each line uses its own saved report times.
    """
    options = _prepare_plot_options(opt)
    results = _by_legend(res_dic)
    if isinstance(options["sim_to_plot_2"], str):
        options["sim_to_plot_2"] = [options["sim_to_plot_2"]]
    if options["sim_to_plot_1"] not in results or set(options["sim_to_plot_2"]) - results.keys():
        raise ValueError("The selected simulation label is missing from the results.")
    selected = results[options["sim_to_plot_1"]]
    return [
        _network_figure(data, selected, t, options, time_step),
        _line_figure(data, res_dic, options, time_step),
    ]


# ==========================================================================
# Optional fixture pressure overlay
# ==========================================================================


def fixture_pressure_table(
    pressures_m,
    demands_m3_s,
    requirements_m,
    *,
    fixture_ids=None,
    zero_flow_tolerance_m3_s=2e-8,
):
    """One solved state: required/actual pressure, margin and positive deficit.

    Inactive fixtures and missing requirements remain explicitly unassessed.
    This table does not establish hydraulic delivery under imposed demands.
    """
    if not np.isfinite(zero_flow_tolerance_m3_s) or zero_flow_tolerance_m3_s < 0:
        raise ValueError("The zero-flow tolerance must be finite and nonnegative.")
    ids = list(requirements_m) if fixture_ids is None else list(fixture_ids)
    rows = []
    for name in ids:
        pressure, flow = float(pressures_m[name]), float(demands_m3_s[name])
        required = requirements_m.get(name)
        if (
            not np.isfinite(pressure)
            or not np.isfinite(flow)
            or (required is not None and (not np.isfinite(required) or required < 0))
        ):
            raise ValueError(
                f"{name}: pressure review requires finite values and nonnegative requirements."
            )
        active = flow > zero_flow_tolerance_m3_s
        assessed = active and required is not None
        margin = pressure - required if assessed else None
        deficit = max(0.0, -margin) if assessed else None
        rows.append(
            dict(
                ID=name,
                demand_Lmin=flow * 60000,
                active=active,
                pressure_actual_m=pressure,
                pressure_actual_kPa=pressure * KPA_PER_METRE,
                pressure_required_m=required,
                pressure_required_kPa=(required * KPA_PER_METRE if required is not None else None),
                pressure_margin_m=margin,
                pressure_margin_kPa=(margin * KPA_PER_METRE if margin is not None else None),
                pressure_deficit_m=deficit,
                pressure_deficit_kPa=(deficit * KPA_PER_METRE if deficit is not None else None),
                status=(
                    "INACTIVE"
                    if not active
                    else ("UNASSESSED" if required is None else "LOW" if deficit > 0 else "PASS")
                ),
            )
        )
    if not rows:
        return pd.DataFrame(columns=["ID", "pressure_deficit_kPa", "status"]).set_index("ID")
    return (
        pd.DataFrame(rows)
        .set_index("ID")
        .sort_values("pressure_deficit_kPa", ascending=False, na_position="last", kind="stable")
    )


def add_pressure_overlay(
    figure,
    data,
    pressures_m,
    demands_m3_s,
    requirements_m,
    *,
    zero_flow_tolerance_m3_s=2e-8,
):
    """Add labelled fixture pass/fail markers to the existing 3-D dashboard."""
    rows = fixture_pressure_table(
        pressures_m,
        demands_m3_s,
        requirements_m,
        zero_flow_tolerance_m3_s=zero_flow_tolerance_m3_s,
    )
    nodes = {n["name"]: n for n in data["nodes"]}
    labels = [name for name in rows.index if name in nodes]
    colors = {
        "LOW": "#c62828",
        "PASS": "#218739",
        "INACTIVE": "#888888",
        "UNASSESSED": "#cc8800",
    }
    hover = []
    for name in labels:
        row = rows.loc[name]
        required = row.pressure_required_kPa
        deficit = row.pressure_deficit_kPa
        hover.append(
            f"{name}<br>Actual: {row.pressure_actual_kPa:.2f} kPa<br>Required: {required:.2f} kPa<br>Deficit: {deficit:.2f} kPa<br>{row.status}"
            if pd.notna(required) and pd.notna(deficit)
            else f"{name}<br>Actual: {row.pressure_actual_kPa:.2f} kPa<br>{row.status}"
        )
    figure.add_trace(
        go.Scatter3d(
            x=[nodes[n]["coordinates"][0] for n in labels],
            y=[nodes[n]["coordinates"][1] for n in labels],
            z=[_display_z(nodes[n]) for n in labels],
            mode="markers+text",
            text=labels,
            textposition="top center",
            marker=dict(size=9, color=[colors[rows.loc[n, "status"]] for n in labels]),
            hovertext=hover,
            hoverinfo="text",
            name="Fixture pressure compliance",
        ),
        row=1,
        col=1,
    )
    return figure


# ==========================================================================
# Interactive Dash viewer
# ==========================================================================


def _on_select_element(element: str, data: dict):
    key = "links" if element == "Link" else "nodes"
    objects = [row["name"] for row in data[key]]
    variables = (
        ["Temperature", "Flow"] if element == "Link" else ["Temperature", "Demand", "Pressure"]
    )
    return objects, objects[0] if objects else None, variables, "Temperature"


def create_dashboard_app(
    *,
    data: dict,
    results_dic: list,
    duration: int,
    time_step: int,
    pressure_requirements_m=None,
    design_review=False,
) -> Dash:
    """Create a dashboard using result metadata, without a case config module.

    Slider positions select actual report frames, including a short final
    interval. Flow and demand display units are L/min.
    """
    from dash import Dash, Input, Output, State, ctx, dcc, html

    if (
        not math.isfinite(time_step)
        or not math.isfinite(duration)
        or time_step <= 0
        or duration < 0
    ):
        raise ValueError("Use a positive time_step and nonnegative duration.")
    lookup = _by_legend(results_dic)
    labels = list(lookup)
    report_times = _report_times(results_dic[0])
    if any(not _report_times(row).equals(report_times) for row in results_dic[1:]):
        raise ValueError("Compared runs must use the same report times.")
    requirements = dict(pressure_requirements_m or {})
    if any(v is not None and (not np.isfinite(v) or v < 0) for v in requirements.values()) or set(
        requirements
    ) - {n["name"] for n in data["nodes"]}:
        raise ValueError(
            "Dashboard pressure requirements must reference displayed nodes and finite nonnegative heads."
        )
    initial_element = "Node" if design_review else "Link"
    objects, default_object, variables, default_variable = _on_select_element(initial_element, data)
    if design_review:
        if not requirements:
            raise ValueError("Design review requires fixture pressure requirements.")
        result = results_dic[0]["results"]
        ranked = fixture_pressure_table(
            result.node["pressure"].iloc[-1],
            result.node["demand"].iloc[-1],
            requirements,
            zero_flow_tolerance_m3_s=results_dic[0].get("zero_flow_tolerance_m3_s", 2e-8),
        )
        default_object, default_variable = ranked.index[0], "Pressure"
    if not objects:
        raise ValueError("The dashboard requires at least one link.")
    last_frame = len(report_times) - 1
    marks = {
        int(i): {
            "label": seconds_to_clock(int(report_times[int(i)]), bool(report_times[-1] >= 86400))
        }
        for i in np.linspace(0, last_frame, min(7, len(report_times)), dtype=int)
    }
    app = Dash(__name__, title="THAPPS · Network and time series")
    # Some Dash releases add a numeric field showing a frame index.
    # Hide it to avoid confusing the index with elapsed seconds.
    slider_options = {}
    if "allow_direct_input" in dcc.Slider().available_properties:
        slider_options["allow_direct_input"] = False
    pressure_columns = [
        ("Fixture", "ID"),
        ("Actual (kPa)", "pressure_actual_kPa"),
        ("Required (kPa)", "pressure_required_kPa"),
        ("Deficit (kPa)", "pressure_deficit_kPa"),
        ("Margin (kPa)", "pressure_margin_kPa"),
        ("Status", "status"),
    ]
    app.layout = html.Div(
        style={
            "fontFamily": "system-ui, sans-serif",
            "color": "#19283c",
            "maxWidth": "1600px",
            "margin": "auto",
            "padding": "12px 24px",
        },
        children=[
            html.H2("THAPPS · Network reports", style={"margin": "0 0 12px"}),
            html.Div("Node summary · current value and maximum in the displayed window"),
            dcc.RadioItems(
                ["Temperature", "Demand", "Pressure"],
                "Pressure" if design_review else "Temperature",
                inline=True,
                id="radio_variable_1",
            ),
            html.Div("Simulation", style={"marginTop": "8px"}),
            dcc.RadioItems(labels, labels[0], inline=True, id="radio_simulation_1"),
            dcc.Graph(figure={}, id="my-network", config={"displaylogo": False}),
            html.Div(
                children=[
                    html.Div(id="pressure-review-label"),
                    html.Div(
                        html.Table(
                            [
                                html.Thead(
                                    html.Tr(
                                        [
                                            html.Th(label, style={"padding": "5px 12px"})
                                            for label, _ in pressure_columns
                                        ]
                                    )
                                ),
                                html.Tbody(id="pressure-review-body"),
                            ],
                            style={
                                "borderCollapse": "collapse",
                                "width": "100%",
                                "textAlign": "left",
                            },
                        ),
                        style={"overflow": "auto", "maxHeight": "360px"},
                    ),
                ],
                style={} if requirements else {"display": "none"},
            ),
            html.Div(
                [
                    html.Button("Previous", id="btn-previous", n_clicks=0, disabled=not last_frame),
                    html.Button("Next", id="btn-next", n_clicks=0, disabled=not last_frame),
                    html.Strong(id="slider-value-text"),
                ],
                style={
                    "display": "flex",
                    "alignItems": "center",
                    "gap": "10px",
                    "margin": "16px 0 8px",
                },
            ),
            dcc.Slider(
                0,
                max(1, last_frame),
                1,
                disabled=not last_frame,
                value=last_frame if design_review else 0,
                marks=marks,
                id="my-slider",
                **slider_options,
            ),
            html.H3("Time series"),
            dcc.RadioItems(["Link", "Node"], initial_element, inline=True, id="radio_element_2"),
            dcc.RadioItems(variables, default_variable, inline=True, id="radio_variable_2"),
            html.Div("Simulations", style={"marginTop": "8px"}),
            dcc.Checklist(labels, labels, inline=True, id="check_simulation_2"),
            html.Div("Location", style={"marginTop": "8px"}),
            dcc.Dropdown(objects, default_object, clearable=False, id="radio_selection_2"),
            dcc.Graph(figure={}, id="my-graph", config={"displaylogo": False}),
        ],
    )

    @app.callback(
        Output("radio_selection_2", "options"),
        Output("radio_selection_2", "value"),
        Output("radio_variable_2", "options"),
        Output("radio_variable_2", "value"),
        Input("radio_element_2", "value"),
    )
    def update_selectable_objects(element):
        if design_review and element == "Node":
            objects, _, variables, _ = _on_select_element(element, data)
            return objects, default_object, variables, "Pressure"
        return _on_select_element(element, data)

    @app.callback(
        Output("my-slider", "value"),
        Input("btn-previous", "n_clicks"),
        Input("btn-next", "n_clicks"),
        State("my-slider", "value"),
        prevent_initial_call=True,
    )
    def update_slider_from_buttons(previous, next_, time):
        if ctx.triggered_id == "btn-previous":
            return max(0, time - 1)
        if ctx.triggered_id == "btn-next":
            return min(last_frame, time + 1)
        return time

    @app.callback(
        Output("slider-value-text", "children"),
        Output("my-network", "figure"),
        Input("my-slider", "value"),
        Input("radio_variable_1", "value"),
        Input("radio_simulation_1", "value"),
    )
    def update_network(frame, variable, simulation):
        time = report_times[int(frame)]
        selected = lookup[simulation]
        options = {"var_to_plot_1": variable.lower()}
        fig = _network_figure(data, selected, time, options, time_step)
        if requirements and variable == "Pressure":
            node = selected["results"].node
            add_pressure_overlay(
                fig,
                data,
                node["pressure"].loc[time],
                node["demand"].loc[time],
                requirements,
                zero_flow_tolerance_m3_s=selected.get("zero_flow_tolerance_m3_s", 2e-8),
            )
        return f"t = {time} s", fig

    # Changing the report frame does not change any of the time series.
    @app.callback(
        Output("my-graph", "figure"),
        Input("radio_element_2", "value"),
        Input("radio_variable_2", "value"),
        Input("check_simulation_2", "value"),
        Input("radio_selection_2", "value"),
    )
    def update_series(element, variable, simulations, obj):
        options = _prepare_plot_options(
            dict(
                elem_to_plot_2=element,
                var_to_plot_2=variable,
                sim_to_plot_1=labels[0],
                sim_to_plot_2=simulations or [],
                obj_to_plot_2=obj,
            )
        )
        return _line_figure(data, results_dic, options, time_step)

    if requirements:

        @app.callback(
            Output("pressure-review-body", "children"),
            Output("pressure-review-label", "children"),
            Input("my-slider", "value"),
            Input("radio_simulation_1", "value"),
        )
        def update_pressure_table(frame, simulation):
            time = report_times[max(0, min(last_frame, int(frame)))]
            selected = lookup[simulation]
            node = selected["results"].node
            rows = fixture_pressure_table(
                node["pressure"].loc[time],
                node["demand"].loc[time],
                requirements,
                zero_flow_tolerance_m3_s=selected.get("zero_flow_tolerance_m3_s", 2e-8),
            )
            values = rows.reset_index().round(3).astype(object).where(lambda x: x.notna(), None)
            table_rows = [
                html.Tr(
                    [
                        html.Td(
                            row[field] if row[field] is not None else "—",
                            style={"padding": "5px 12px"},
                        )
                        for _, field in pressure_columns
                    ],
                    style={"backgroundColor": ("#ffebee" if row["status"] == "LOW" else "white")},
                )
                for row in values.to_dict("records")
            ]
            return (
                table_rows,
                f"{simulation} · t = {time:g} s · "
                f"{int((rows.status == 'LOW').sum())} below the required pressure · "
                f"{int((rows.status == 'UNASSESSED').sum())} active without a requirement",
            )

    return app


def run_dashboard(
    app,
    open_browser: bool = True,
    host: str = "127.0.0.1",
    port: int = 8050,
    debug: bool = False,
):
    """
    Launch the Dash application.

    Parameters
    ----------
    app : dash.Dash
        Dash application instance.
    open_browser : bool, optional
        Whether to open the default browser automatically.
    host : str, optional
        Host address used by the Dash server.
    port : int, optional
        Port number used by the Dash server.
    debug : bool, optional
        Whether to run Dash in debug mode.

    Returns
    -------
    None
    """
    if open_browser:
        webbrowser.open(f"http://{host}:{port}/")

    app.run(host=host, port=port, debug=debug)


# ==========================================================================
# Standalone HTML map exporter
# ==========================================================================

METRICS = {
    "temperature": dict(
        label="Maximum bulk temperature · all physical links",
        unit="°C",
        field="T_max_C",
        time="T_max_time_s",
        scale=1,
    ),
    "domain": dict(
        label="Network classification",
        unit="",
        field="domain",
        time=None,
        scale=1,
        categorical=True,
        categories=[
            dict(label="Cold distribution", color="#1674cc"),
            dict(label="Hot distribution", color="#db343b"),
            dict(label="Production", color="#68717b"),
            dict(label="Circulation return", color="#a2a8ae"),
        ],
    ),
    "age": dict(
        label="Maximum link-mean water age",
        unit="h",
        field="water_age_mean_max_s",
        time="water_age_mean_max_time_s",
        scale=3600,
    ),
    "wall": dict(
        label="TWPE · fixed-link exposure",
        unit="equivalent h",
        field="TWPE_s",
        time=None,
        scale=3600,
    ),
    "bulkD": dict(
        label="TWBE · distribution-referenced history",
        unit="equivalent h",
        field="D_peak_TWBE_D_s",
        time="D_peak_time_s",
        scale=3600,
    ),
    "bulkSrc": dict(
        label="TWBE · source-referenced history",
        unit="equivalent h",
        field="src_peak_TWBE_src_s",
        time="src_peak_time_s",
        scale=3600,
    ),
    "lrD": dict(field="D_peak_TLRP_D_log10", scale=1),
    "lrFullD": dict(field="D_peak_TLRP_full_log10", scale=1),
    "lrSrc": dict(field="src_peak_TLRP_D_log10", scale=1),
    "lrFullSrc": dict(field="src_peak_TLRP_full_log10", scale=1),
}


@dataclass
class Case:
    label: str
    run: Path
    inp: Path
    geometry: Path | None = None
    equipment: Path | None = None
    map_units_per_metre: float | None = None
    radial: bool = False
    series_nodes: str | tuple[str, ...] | list[str] = ()
    series_links: str | tuple[str, ...] | list[str] = ()
    series_window_s: tuple[float, float] | None = None


def number(value):
    if value in ("", None):
        return None
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Nonfinite map value.")
    return result


def _inp_geometry(path):
    # Read geometry only; no hydraulic solve, roughness validation or rewriting.
    from types import SimpleNamespace

    sections = {}
    section = ""
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = line.split(";", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            section = line.upper()
            sections.setdefault(section, [])
        else:
            sections.setdefault(section, []).append(line.split())
    units = next(
        (r[1].upper() for r in sections.get("[OPTIONS]", []) if r[0].upper() == "UNITS"), "GPM"
    )
    if units not in {"CFS", "GPM", "MGD", "IMGD", "AFD", "LPS", "LPM", "MLD", "CMH", "CMD", "CMS"}:
        raise ValueError("Unknown INP flow units.")
    metric = units in {"LPS", "LPM", "MLD", "CMH", "CMD", "CMS"}
    length_scale = 1.0 if metric else 0.3048
    diameter_scale = 0.001 if metric else 0.0254
    xy = {r[0]: (float(r[1]), float(r[2])) for r in sections.get("[COORDINATES]", [])}
    nodes = {}
    for key in ["[JUNCTIONS]", "[TANKS]", "[RESERVOIRS]"]:
        for r in sections.get(key, []):
            if r[0] not in xy:
                raise ValueError("INP node lacks map coordinates: " + r[0])
            kw = {} if key == "[RESERVOIRS]" else {"elevation": float(r[1]) * length_scale}
            nodes[r[0]] = SimpleNamespace(coordinates=xy[r[0]], **kw)
    vertices = {}
    for r in sections.get("[VERTICES]", []):
        vertices.setdefault(r[0], []).append((float(r[1]), float(r[2])))
    links = {
        r[0]: SimpleNamespace(
            start_node_name=r[1],
            end_node_name=r[2],
            length=float(r[3]) * length_scale,
            diameter=float(r[4]) * diameter_scale,
            vertices=vertices.get(r[0], []),
        )
        for r in sections.get("[PIPES]", [])
    }
    pumps = [
        (r[0], SimpleNamespace(start_node_name=r[1], end_node_name=r[2]))
        for r in sections.get("[PUMPS]", [])
    ]
    ports = {r[0] for r in sections.get("[VALVES]", [])}
    mixer_nodes = {name for name in nodes if "VH_" + name in ports and "VC_" + name in ports}
    return SimpleNamespace(
        mixer_nodes=mixer_nodes,
        nodes=lambda: list(nodes.items()),
        get_link=lambda name: links[name],
        pipe_ids=set(links),
        pumps=lambda: pumps,
    )


# Cumulative layers mark the last contributing report. Peak layers mark
# the first one-second interval that reaches the maximum mean rate.
RADIAL_LAYERS = {
    "heatGross": (
        "Cumulative gross radial exchange",
        "Q_gross_kWh_per_m",
        "Q_gross_last_exchange_s",
    ),
    "heatIn": ("Cumulative radial heat gain", "Q_in_kWh_per_m", "Q_in_last_gain_s"),
    "heatOut": ("Cumulative radial heat loss", "Q_out_kWh_per_m", "Q_out_last_loss_s"),
    "heatPeakGross": ("Peak gross radial exchange rate", "peak_gross_W_per_m", "peak_gross_time_s"),
    "heatPeakIn": ("Peak radial heat gain rate", "peak_gain_W_per_m", "peak_gain_time_s"),
    "heatPeakOut": ("Peak radial heat loss rate", "peak_loss_W_per_m", "peak_loss_time_s"),
}


def _add_radial_layers(run, label, links, duration):
    """Read one-second heat chunks and retain the original per-link totals and peaks."""
    from .heat_loss import reduce_radial

    lengths = {link["id"]: link["length_m"] for link in links if link["kind"] == "pipe"}
    rows = reduce_radial(run, label, lengths, duration).to_dict("index")
    for link in links:
        row = rows.get(link["id"])
        for key, (_, field, time_key) in RADIAL_LAYERS.items():
            link["values"][key] = None if row is None else float(row[field])
            stamp = row[time_key] if row is not None else None
            link["times"][key] = None if pd.isna(stamp) else int(stamp)


def _selected_series(spec, record, duration):
    """Read selected columns only. The map still describes the entire assessment."""
    if not spec.series_nodes and not spec.series_links and spec.series_window_s is None:
        return None
    if not spec.series_nodes and not spec.series_links:
        raise ValueError("Choose at least one node or link for the time series.")
    if spec.series_window_s is None or len(spec.series_window_s) != 2:
        raise ValueError("Choose a start and end time for the series window.")
    start, end = spec.series_window_s
    if not 0 <= start <= end <= duration:
        raise ValueError("Choose a series window within the completed run.")
    times = None
    traces = []

    def read(table, ids):
        nonlocal times
        frame = read_result_table(
            spec.run, record, table, columns=ids, start_time_s=start, end_time_s=end
        )
        if not len(frame):
            raise ValueError("No saved reports fall in the requested series window.")
        if times is None:
            _check_report_times(frame.index)
            times = frame.index
        elif not frame.index.equals(times):
            raise ValueError(f"{table}: series report times do not match.")
        if not np.isfinite(frame.to_numpy(dtype=float)).all():
            raise ValueError(f"{table}: nonfinite series value.")
        return frame

    # The result tables already express flow and demand in L/min.
    for kind, names, quantity in (
        ("Node", spec.series_nodes, "Demand"),
        ("Link", spec.series_links, "Flow"),
    ):
        if not names:
            continue
        ids = [names] if isinstance(names, str) else list(dict.fromkeys(names))
        temperature = read(f"{kind} Temperature (C)", ids)
        flow = read(f"{kind} {quantity} (L_min)", ids)
        for name in ids:
            traces.append(
                dict(
                    kind=kind,
                    id=name,
                    temperature_C=temperature[name].tolist(),
                    flow_L_min=flow[name].tolist(),
                )
            )
    return dict(times_s=times.tolist(), traces=traces)


def _map_headline(links, summary):
    """Keep unrestricted spatial maxima separate from the run's optional screen."""
    from .indicators import screened_hot_peak

    headline = {}
    for side, domain in [("cold", "cold_water_distribution"), ("hot", "hot_water_distribution")]:
        for kind, key in [("TWPE", "wall"), ("TWBE", "bulkD")]:
            values = (link["values"][key] for link in links if link["domain"] == domain)
            headline[kind + "_" + side] = max((v for v in values if v is not None), default=None)
    limit = summary["parameters"].get("hot_tlrp_limit_log10_per_day")
    if limit is not None:
        hot = [link for link in links if link["domain"] == "hot_water_distribution"]
        if any(l["values"].get(k) is None for l in hot for k in ("wall", "fixedTreatment")):
            raise ValueError("Screening requires TWPE and fixed-location TLRP for each hot link.")
        peak, location = screened_hot_peak(
            {l["id"]: l["values"]["wall"] for l in hot},
            {l["id"]: l["values"]["fixedTreatment"] for l in hot},
            {l["id"]: l["domain"] for l in hot},
            summary["duration_s"],
            limit,
        )
        headline.update(TWPE_hot_screened=peak, screened_id=location, daily_limit=limit)
    for key in ("TWPE_cold", "TWPE_hot", "TWBE_cold", "TWBE_hot", "TWPE_hot_screened"):
        field = key + "_max_s"
        if field in summary and key in headline:
            reported, value = summary[field], headline[key]
            if (reported is None) != (value is None) or (
                value is not None and not math.isclose(value * 3600, reported, abs_tol=1e-8)
            ):
                raise ValueError(f"{field}: per-link values disagree with the indicator summary.")
    return headline


def load_case(spec):
    """Read a completed case and check the map against its run and dimensions."""
    run = Path(spec.run)
    inp = Path(spec.inp)
    summary = json.loads((run / "indicators/indicator_summary.json").read_text(encoding="utf-8"))
    record = json.loads((run / "run_summary.json").read_text(encoding="utf-8"))
    if not summary["complete"] or not record.get("metadata", {}).get("complete", False):
        raise ValueError("Spatial maxima require completed runs.")
    for field in ("duration_s", "report_frames"):
        saved = record.get("summary", {}).get(field)
        if saved is not None and field in summary and saved != summary[field]:
            raise ValueError(f"{field}: the indicator and hydraulic reports differ.")
    original = record.get("coupled", {}).get("indicators")
    if original and original != summary:
        raise ValueError("The saved indicator summary differs from the completed run.")
    digest = hashlib.sha256(inp.read_bytes()).hexdigest()
    expected = record.get("metadata", {}).get("input_files", {}).get("inp", {}).get("sha256")
    if expected and expected != digest:
        raise ValueError("INP does not match saved run: " + spec.label)
    metadata = record.get("metadata", {})
    unit = float(
        metadata.get("map_units_per_metre", 1)
        if spec.map_units_per_metre is None
        else spec.map_units_per_metre
    )
    if not math.isfinite(unit) or unit <= 0:
        raise ValueError("Map units per metre must be positive.")
    wn = _inp_geometry(inp)
    geo = json.loads(Path(spec.geometry).read_text(encoding="utf-8")) if spec.geometry else {}
    equipment = (
        json.loads(Path(spec.equipment).read_text(encoding="utf-8")) if spec.equipment else {}
    )
    node_meta = {n["ID"]: n for n in geo.get("nodes", [])}
    link_meta = {l["ID"]: l for l in geo.get("links", [])}
    fixtures = record.get("coupled", {}).get("fixture_ids", metadata.get("fixture_ids", []))
    demand = set(fixtures) | set(equipment.get("demand_nodes", []))
    tmvs = set(equipment.get("tmv_nodes", wn.mixer_nodes))
    nodes = {}
    for name, node in wn.nodes():
        m = node_meta.get(name, {})
        x, y = [v / unit for v in node.coordinates]
        z = float(getattr(node, "elevation", m.get("z_m", 0)))
        if m and any(abs(v - m[k]) > 1e-6 for v, k in [(x, "x_m"), (y, "y_m"), (z, "z_m")]):
            raise ValueError("Geometry/INP node mismatch: " + name)
        role = m.get("role", "tmv" if name in tmvs else "demand" if name in demand else "junction")
        nodes[name] = dict(
            id=name, x=x, y=y, z=z, role=role, group=m.get("group"), label=m.get("label", name)
        )
    with (run / "indicators/indicator_pipe_map.csv").open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if len({r["ID"] for r in rows}) != len(rows):
        raise ValueError("Duplicate physical metric IDs.")
    links = []
    expected_pipes = record.get("summary", {}).get("ordinary_pipes")
    if (
        expected_pipes is not None
        and rows
        and "thermal_kind" in rows[0]
        and sum(r["thermal_kind"] == "pipe" for r in rows) != expected_pipes
    ):
        raise ValueError("The pipe map does not cover the saved ordinary pipes.")
    if {r["ID"] for r in rows} - wn.pipe_ids:
        raise ValueError("The pipe map references an unknown INP pipe.")
    location_count = sum(r.get("TLRP_location_log10") not in ("", None) for r in rows)
    if 0 < location_count < len(rows):
        raise ValueError("The map contains a partial fixed-location TLRP record.")
    has_location = bool(location_count)
    for r in rows:
        name = r["ID"]
        link = wn.get_link(name)
        m = link_meta.get(name, {})
        if not math.isclose(
            float(r["length_m"]), link.length, abs_tol=1e-7, rel_tol=0
        ) or not math.isclose(
            float(r["internal_diameter_m"]), link.diameter, abs_tol=1e-7, rel_tol=0
        ):
            raise ValueError("Metric/INP dimensions differ: " + name)
        a, b = nodes[link.start_node_name], nodes[link.end_node_name]
        points = _pipe_points(
            [a[k] for k in "xyz"],
            [b[k] for k in "xyz"],
            [(x / unit, y / unit) for x, y in link.vertices],
        )
        values = {}
        for key, met in METRICS.items():
            if key != "domain":
                value = number(r.get(met["field"]))
                values[key] = None if value is None else value / met["scale"]
        values["domain"] = [
            "cold_water_distribution",
            "hot_water_distribution",
            "production",
            "circulation_return",
        ].index(r["domain"])
        times = {
            k: number(r.get(met.get("time"))) if met.get("time") else summary["duration_s"]
            for k, met in METRICS.items()
        }
        if values["temperature"] is None:
            values["temperature"] = number(r.get("T_CW_max_C"))
            times["temperature"] = number(r.get("T_CW_max_time_s"))
        if has_location:
            values["fixedTreatment"] = float(r["TLRP_location_log10"])
            times["fixedTreatment"] = number(r.get("TLRP_location_first_max_time_s"))
        links.append(
            dict(
                id=name,
                a=a["id"],
                b=b["id"],
                points=points,
                length_m=link.length,
                diameter_mm=link.diameter * 1000,
                domain=r["domain"],
                recorded_domain=r["domain"],
                route=m.get("route", ""),
                group=m.get("group"),
                kind=r.get("thermal_kind") or m.get("element_type", "pipe"),
                values=values,
                times=times,
                paired_minimum_at_peak={
                    "bulkD": number(r.get("D_peak_TWBE_D_min_at_peak_s")),
                    "bulkSrc": number(r.get("src_peak_TWBE_src_min_at_peak_s")),
                },
                paired_at_peak={
                    "bulkD": dict(alternative_s=number(r.get("D_peak_TWBE_src_s"))),
                    "bulkSrc": dict(alternative_s=number(r.get("src_peak_TWBE_D_s"))),
                },
            )
        )
    fixed = run / "indicators/fixed_location_treatment.json"
    if fixed.exists():
        saved = json.loads(fixed.read_text(encoding="utf-8"))
        metric_hash = hashlib.sha256(
            (run / "indicators/indicator_pipe_map.csv").read_bytes()
        ).hexdigest()
        if (
            saved.get("indicator_map_sha256") != metric_hash
            or saved.get("inp_sha256") != digest
            or saved.get("duration_s") != summary["duration_s"]
            or set(saved["values"]) != {l["id"] for l in links}
        ):
            raise ValueError("Fixed-link treatment does not match the saved assessment.")
        for l in links:
            point = saved["values"][l["id"]]
            if not has_location:
                l["values"]["fixedTreatment"] = float(point["value"])
                l["times"]["fixedTreatment"] = float(point["first_max_time_s"])
            if "temperature_max_C" in point:
                l["values"]["temperature"] = float(point["temperature_max_C"])
                l["times"]["temperature"] = float(point["temperature_max_time_s"])
    for link in links:
        for key, time in link["times"].items():
            if time is not None and not 0 <= time <= summary["duration_s"]:
                raise ValueError(f"{link['id']}: {key} time falls outside the assessment.")
    if spec.radial:
        _add_radial_layers(run, spec.label, links, summary["duration_s"])
    headline = _map_headline(links, summary)
    series = _selected_series(spec, record, summary["duration_s"])
    pumps = []
    for name, pump in wn.pumps():
        a, b = nodes[pump.start_node_name], nodes[pump.end_node_name]
        pumps.append(dict(id=name, point=[(a[k] + b[k]) / 2 for k in ["x", "y", "z"]]))
    from .inputs import describe_heaters

    descriptions = describe_heaters(
        [
            dict(
                ID=l["id"],
                from_node=l["a"],
                to_node=l["b"],
                length_m=l["length_m"],
                diameter_m=l["diameter_mm"] / 1000,
            )
            for l in links
            if l["kind"] == "heater"
        ],
        {n: [d[k] for k in ["x", "y", "z"]] for n, d in nodes.items()},
        allow_flat_legacy=True,
    )
    tanks = equipment.get("tanks", descriptions)
    for tank in tanks:
        if (
            not all(math.isfinite(float(tank[k])) for k in ["x", "y", "z0", "z1", "radius_m"])
            or tank["radius_m"] <= 0
            or tank["z1"] <= tank["z0"]
        ):
            raise ValueError("Invalid physical tank envelope.")
        tank.setdefault(
            "envelope_basis",
            "Explicit physical envelope metadata; independent of equivalent storage diameter.",
        )
    return (
        dict(
            label=str(spec.label),
            nodes=list(nodes.values()),
            links=links,
            pumps=pumps,
            tanks=tanks,
            heaters=descriptions,
            headline=headline,
            series=series,
        ),
        summary,
        dict(
            inp_sha256=digest,
            inp_hash_matches_run=True if expected else None,
            metric_rows=len(rows),
            time_series=None
            if series is None
            else dict(
                first_report_s=series["times_s"][0],
                last_report_s=series["times_s"][-1],
                reports=len(series["times_s"]),
                locations=[(t["kind"], t["id"]) for t in series["traces"]],
            ),
            dimensions_checked=True,
            geometry_checked=bool(geo),
            map_units_per_metre=unit,
        ),
    )


def export(cases, output, *, start_weekday=None, start_seconds=0):
    """Export bounded compact maps; load no full thermal/hydraulic time histories."""
    if not cases:
        raise ValueError("Supply at least one case.")
    payload = dict(
        cases={},
        metrics={k: dict(v) for k, v in METRICS.items() if not k.startswith("lr")},
        views={},
        start_clock_s=None,
        day_names=[],
    )
    # Paired treatment fields stay in link values, never standalone selectors.
    audits = {}
    horizons = set()
    parameter_sets = set()
    fixed_bases = set()
    if len({str(c.label) for c in cases}) != len(cases):
        raise ValueError("Use a distinct label for each mapped run.")
    for i, spec in enumerate(cases):
        data, summary, audit = load_case(spec)
        key = "case" + str(i)
        payload["cases"][key] = data
        audits[key] = audit
        horizons.add(summary["duration_s"])
        fixed_bases.add(summary["parameters"].get("fixed_location_temperature", "link_bulk"))
        parameter_sets.add(
            json.dumps(
                {
                    k: summary["parameters"].get(k)
                    for k in [
                        "wall_cardinal_C",
                        "bulk_cardinal_C",
                        "inactivation",
                        "hot_tlrp_limit_log10_per_day",
                    ]
                },
                sort_keys=True,
            )
        )
    if len(fixed_bases) != 1:
        raise ValueError("Use one fixed-location temperature basis per comparison.")
    surface = fixed_bases.pop() == "inner_surface"
    payload["fixed_location_temperature"] = "inner_surface" if surface else "link_bulk"
    if surface:
        payload["metrics"]["wall"]["label"] = "TWPE · wetted inner surface"
    if len(horizons) != 1 or len(parameter_sets) != 1:
        raise ValueError(
            "Use completed equal-duration cases with the same indicator response parameters."
        )
    payload["duration_s"] = horizons.pop()
    payload["temperature_coverage"] = {
        k: dict(
            known=sum(l["values"]["temperature"] is not None for l in c["links"]),
            total=len(c["links"]),
        )
        for k, c in payload["cases"].items()
    }
    if any(
        any("fixedTreatment" in l["values"] for l in c["links"]) for c in payload["cases"].values()
    ):
        payload["metrics"]["fixedTreatment"] = dict(
            label=(
                "Fixed-link TLRP · wetted inner surface"
                if surface
                else "Fixed-link TLRP · bulk-temperature proxy"
            ),
            unit="log10 potential",
        )
        for c in payload["cases"].values():
            for l in c["links"]:
                l["values"].setdefault("fixedTreatment", None)
                l["times"].setdefault("fixedTreatment", None)
    if not any(
        l["values"]["age"] is not None for c in payload["cases"].values() for l in c["links"]
    ):
        payload["metrics"].pop("age")
    if any(case.radial for case in cases):
        for key, (label, field, _) in RADIAL_LAYERS.items():
            unit = "W/m" if field.endswith("_W_per_m") else "kWh/m"
            payload["metrics"][key] = dict(label=label, unit=unit)
            for data in payload["cases"].values():
                for link in data["links"]:
                    link["values"].setdefault(key, None)
                    link["times"].setdefault(key, None)
    for k, m in payload["metrics"].items():
        vals = [
            l["values"][k]
            for c in payload["cases"].values()
            for l in c["links"]
            if l["values"].get(k) is not None
        ]
        m["range"] = [
            min([0] + vals) if k != "temperature" else min(vals, default=0),
            max(vals, default=1),
        ]
        if m["range"][0] == m["range"][1]:
            m["range"][1] = m["range"][0] + 1

    def bounds(points, label):
        return dict(
            label=label,
            **{
                axis: [min(p[j] for p in points) - 1, max(p[j] for p in points) + 1]
                for j, axis in enumerate(["x", "y", "z"])
            },
        )

    allpoints = [p for c in payload["cases"].values() for l in c["links"] for p in l["points"]]
    if not allpoints:
        raise ValueError("No physical pipe maps.")
    payload["views"]["full"] = bounds(allpoints, "Whole network")
    groups = sorted(
        {
            str(l["group"])
            for c in payload["cases"].values()
            for l in c["links"]
            if l["group"] is not None
        }
    )
    for i, group in enumerate(groups):
        payload["views"]["group" + str(i)] = bounds(
            [
                p
                for c in payload["cases"].values()
                for l in c["links"]
                if str(l["group"]) == group
                for p in l["points"]
            ],
            "Group " + group,
        )
    for key, c in payload["cases"].items():
        ps = [p for l in c["links"] if l["kind"] == "heater" for p in l["points"]]
        if ps:
            payload["views"]["equipment" + key] = bounds(ps, c["label"] + " · heaters")
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    if start_seconds and start_weekday is None:
        raise ValueError("Specify a weekday when supplying a starting clock time.")
    if start_weekday is not None:
        if (
            start_weekday not in days
            or not 0 <= start_seconds < 86400
            or int(start_seconds) != start_seconds
        ):
            raise ValueError("Invalid display clock origin.")
        offset = days.index(start_weekday)
        payload["day_names"] = days[offset:] + days[:offset]
        payload["start_clock_s"] = start_seconds
    template_path = Path(__file__).with_name("assets") / "indicator_dashboard.html"
    template = template_path.read_text(encoding="utf-8")
    panels = []
    tables = []
    for key, c in payload["cases"].items():
        label = escape_html(c["label"])

        def f(k):
            v = c["headline"][k]
            return "N/A" if v is None else f"{v:.3f}"

        indicators = (
            f'<div class="small">Unrestricted maximum TWPE (equivalent h) · '
            f"cold {f('TWPE_cold')} · hot {f('TWPE_hot')}"
        )
        if "daily_limit" in c["headline"]:
            headline = c["headline"]
            location = headline["screened_id"]
            link = f" at {escape_html(location)}" if location else ""
            indicators += (
                f"<br>Screened hot maximum TWPE (equivalent h) · {f('TWPE_hot_screened')}"
                f"{link} · mean fixed-location TLRP &lt; {headline['daily_limit']:g} log₁₀/day"
            )
        indicators += (
            f"<br>Maximum distribution-referenced TWBE (equivalent h) · "
            f"cold {f('TWBE_cold')} · hot {f('TWBE_hot')}</div>"
        )
        panels.append(
            f'<section class="panel"><div class="panelhead"><h2>{label}</h2>{indicators}<div class="peak" id="peak{key}"></div><button class="peakbutton" data-case="{key}">Locate maximum</button></div><div class="chart" id="map{key}"></div><div class="legend">★ Maximum in selected scope · lime pumps · purple TMVs</div></section>'
        )
        tables.append(
            f'<section class="tablebox"><h3>{label} · Ranked locations</h3><div id="table{key}"></div></section>'
        )
    from plotly.offline import get_plotlyjs

    page = template.replace(
        "/*ASSESSMENT_DESCRIPTION*/",
        f"Duration {payload['duration_s'] / 3600:g} h. Each model link can reach its maximum at a different time.",
    )
    page = page.replace("/*CASE_PANELS*/", "".join(panels)).replace(
        "/*CASE_TABLES*/", "".join(tables)
    )
    page = page.replace(
        "/*MAP_DATA*/",
        json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("</", "<\\/"),
    ).replace("/*PLOTLY_LIBRARY*/", get_plotlyjs())
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8")
    output.with_suffix(".audit.json").write_text(json.dumps(audits, indent=2), encoding="utf-8")
    return output


def export_map(
    run,
    inp,
    output,
    *,
    label="Network",
    map_units_per_metre=None,
    geometry=None,
    equipment=None,
    start_weekday=None,
    start_seconds=0,
    radial=False,
    series_nodes=(),
    series_links=(),
    series_window_s=None,
):
    """Build a standalone map for one completed network run.

    Parameters
    ----------
    run, inp, output : path-like
        Completed run directory, matching INP file and destination HTML file.
    label : str
        Display name for the network.
    map_units_per_metre : float or None
        Plan scale. Defaults to the run metadata or one map unit per metre.
    geometry, equipment : path-like or None
        Optional map annotations and physical equipment dimensions.
    start_weekday, start_seconds : str or None, int
        Optional local weekday and seconds since midnight for display.
    radial : bool
        Include cumulative and peak radial heat per metre. Requires one-second
        heat chunks and a matching energy ledger. Large exports can take time.
    series_nodes, series_links : str or sequence of str
        Optional IDs for temperature and demand or flow plots.
    series_window_s : pair of numbers or None
        Inclusive elapsed-second limits for the plots. Required if IDs are given.
        Map indicators always cover the entire assessment.

    Returns
    -------
    pathlib.Path
        Standalone HTML file. A companion audit records the input checks.
    """
    spec = Case(
        label,
        Path(run),
        Path(inp),
        Path(geometry) if geometry else None,
        Path(equipment) if equipment else None,
        map_units_per_metre,
        radial,
        series_nodes=series_nodes,
        series_links=series_links,
        series_window_s=series_window_s,
    )
    return export([spec], output, start_weekday=start_weekday, start_seconds=start_seconds)


# ==========================================================================
# Offline network dashboard and indexed history
# ==========================================================================

def _device_connections(inp, model):
    """Read INP incidence independently of node layout and link direction."""
    sections = {}
    section = None
    for raw in inp.read_text(encoding="utf-8-sig").splitlines():
        line = raw.split(";")[0].strip()
        if line.startswith("["):
            section = line.upper().strip("[] ")
            sections[section] = []
        elif line and section:
            sections[section].append(line.split())
    ends = {}
    adj = defaultdict(list)
    for section in ("PIPES", "PUMPS", "VALVES"):
        for key, a, b, *_ in sections.get(section, []):
            adj[a].append(key)
            adj[b].append(key)
            ends[key] = (a, b)
    physical = {l["id"] for l in model["links"]}

    def upstream(valve):
        # The FCV outlet can connect through a separate pipe before mixing.
        node = ends[valve][0]
        previous = valve
        visited = set()
        while node not in visited:
            visited.add(node)
            choices = [k for k in adj[node] if k != previous]
            if len(choices) != 1:
                raise ValueError("Ambiguous inlet for " + valve)
            previous = choices[0]
            if previous in physical:
                return previous
            a, b = ends[previous]
            node = a if b == node else b
        raise ValueError("Cycle in accessory chain for " + valve)

    sources = {row[0] for row in sections.get("RESERVOIRS", [])}
    visible = {n["id"] for n in model["nodes"]}
    for source in list(sources):
        if source not in visible:
            for k in adj[source]:
                if k not in physical:
                    sources.update(ends[k])
    for n in model["nodes"]:
        if n["id"] in sources:
            n["role"] = "source"
    cvs = {row[0] for row in sections.get("PIPES", []) if "CV" in [s.upper() for s in row[3:]]}
    for l in model["links"]:
        l["checkValve"] = l["id"] in cvs
    return upstream, {
        key: kind.upper() for key, a, b, diam, kind, *_ in sections.get("VALVES", [])
    }


def _device_reports(read, model, times, upstream, valve_types):
    """Use the TMV keys exactly as stored. The FCV inlet mapping is the THAPPS convention."""
    flow = read("Link Flow (L_min)")
    states = (
        read("Link Status")
        if (
            valve_types or model["pumps"] or any(link.get("checkValve") for link in model["links"])
        )
        else pd.DataFrame()
    )
    pumps = [p["id"] for p in model["pumps"]]
    tmv_names = set()
    tmv_names.update(
        v[3:] for v in valve_types if v.startswith("VH_") and "VC_" + v[3:] in valve_types
    )
    order = []
    if tmv_names:
        tm = read("TMV History (SI)")
        keys = tm.index.get_level_values(1).unique().tolist()
        if not set(keys) >= tmv_names:
            raise ValueError("Missing TMV histories")
        order.extend(k for k in keys if k not in order)
        if len(order) != len(set(order)):
            raise ValueError("Duplicate TMV IDs")
    valves = []
    mixers = []
    requests = []
    for name in order:
        block = tm.xs(name, level=1).loc[times]
        mixer = dict(
            id=name, ports=[], basis=block.temperature_basis.tolist(), mode=block["mode"].tolist()
        )
        for key, field in [
            ("target", "target_T_C"),
            ("mix", "predicted_mixed_T_C"),
            ("fraction", "hot_fraction"),
        ]:
            mixer[key] = [float(v) if pd.notna(v) else None for v in block[field]]
        for side, prefix in [("hot", "VH_"), ("cold", "VC_")]:
            key = prefix + name
            if not (block[side + "_status"].values == states.loc[times, key].values).all():
                raise ValueError(key)
            if not np.allclose(
                block[side + "_actual_m3_s"].values * 60000,
                flow.loc[times, key].values,
                rtol=1e-7,
                atol=1e-10,
            ):
                raise ValueError("Disagreement in actual flow for " + key)
            if valve_types.get(key) != "FCV":
                raise ValueError("Expected an FCV for " + key)
            sensor = upstream(key)
            mixer["ports"].append(
                dict(
                    id=key,
                    side=side,
                    pipe=sensor,
                    sample=block[side + "_inlet_T_C"].tolist(),
                    endpoint=block[side + "_endpoint_T_C"].tolist(),
                )
            )
            valves.append(key)
            requests.append((block[side + "_setting_m3_s"] * 60000).tolist())
        mixers.append(mixer)
    cvs = [l["id"] for l in model["links"] if l.get("checkValve") and l["kind"] == "pipe"]
    standalone = {name: kind for name, kind in valve_types.items() if name not in valves}
    valves.extend(standalone)
    valves.extend(cvs)
    if pumps:
        ph = read("Pump History (SI)")
    substeps = (
        read("Diagnostics (SI)").loc[times, "tmv_substeps_next_interval"].astype(int).tolist()
        if order
        else [0] * len(times)
    )
    status = {"OPEN": 1, "ACTIVE": 2, "CLOSED": 0}

    def statuses(cols):
        return [[status[v] for v in states.loc[times, k]] for k in cols]

    rows = dict(
        vState=statuses(valves),
        vFlow=flow.loc[times, valves].values.T.tolist(),
        vRequest=requests,
        pState=statuses(pumps),
    )
    for key, col, factor in [
        ("pActual", "achieved_flow_m3_s", 60000),
        ("pRequest", "requested_flow_m3_s", 60000),
        ("pDelta", "head_gain_m", 1),
        ("pReturn", "return_inlet_T_C", 1),
    ]:
        rows[key] = [(ph.xs(n, level=1).loc[times, col] * factor).tolist() for n in pumps]
    return dict(
        valveIds=valves,
        pumpIds=pumps,
        controlledCount=len(requests),
        mixers=mixers,
        parts=substeps,
        rows=rows,
        independent=standalone,
        checks=cvs,
    )


def _dashboard_surface(run, pipes):
    """Keep occupied bins only, with unrounded area-time means and durations."""
    from .indicators import ctmi, reweight_surface

    path = run / "indicators" / "surface_duration.npz"
    report = json.loads((path.parent / "indicator_summary.json").read_text())
    params = report["parameters"]
    response = params["wall_cardinal_C"]
    duration = float(report["duration_s"])
    if not report["complete"] or duration <= 0:
        raise ValueError("Incomplete run")
    metadata = dict(
        cardinal=response,
        limit=params.get("hot_tlrp_limit_log10_per_day"),
        duration=duration,
        bins=0,
        width=None,
        error=None,
        available=False,
    )
    if not path.is_file() or params.get("fixed_location_temperature") != "inner_surface":
        return metadata, b""
    reference = reweight_surface(path, lambda T: np.array([ctmi(t, response) for t in T]))
    with np.load(path, allow_pickle=False) as data:
        if float(data["duration_s"]) != duration:
            raise ValueError("Wrong surface history duration")
        indices = {n: i for i, n in enumerate(data["link_id"].tolist())}
        a = [indices[l["id"]] for l in pipes]
        sec = data["seconds"][a]
        temperature = data["mean_C"][a]
        i, j = np.nonzero(sec)
        offsets = np.r_[0, np.cumsum(np.bincount(i, minlength=len(a)))]
        body = np.r_[offsets, temperature[i, j], sec[i, j]].astype("<f8").tobytes()
        errors = [abs(reference[l["id"]] - l["values"]["wall"] * 3600) for l in pipes]
        metadata.update(
            width=1 / int(data["bins_per_C"]), error=max(errors), available=True, bins=len(i)
        )
    return metadata, body


def _dashboard_bytes(data):
    if isinstance(data, bytes):
        return data
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _heater_boundaries(model, boundaries):
    """Map each signed boundary to one or more parallel link rows."""
    if boundaries is None:
        return []
    if not isinstance(boundaries, dict) or not boundaries:
        raise ValueError("Supply a non-empty object of heater boundary link sets.")
    allowed = ("fresh", "bypass", "outlet", "distribution")
    if set(boundaries).difference(allowed):
        raise ValueError("Choose heater boundary names from " + ", ".join(allowed))
    lookup = {link["id"]: i for i, link in enumerate(model["links"])}
    result = []
    for name in allowed:
        if name not in boundaries:
            continue
        members = boundaries[name]
        if not isinstance(members, dict) or not members:
            raise ValueError(f"Supply a non-empty link-to-direction object for {name}.")
        indices = []
        for link, direction in members.items():
            if link not in lookup or type(direction) is not int or direction not in (-1, 1):
                raise ValueError(f"Check the link ID and direction (+1 or -1) for {name}: {link}")
            indices.append([lookup[link], direction])
        result.append(dict(name=name, rows=indices))
    if set(boundaries.get("fresh") or {}) & set(boundaries.get("bypass") or {}):
        raise ValueError("Fresh and bypass boundaries must be disjoint.")
    return result


def _add_boundary_volumes(boundaries, flow, times, duration, totals):
    """A signed flow report in L/min applies to the following second."""
    stop = len(times) - int(times[-1] == duration)
    for n, boundary in enumerate(boundaries):
        totals[n] += math.fsum(
            sign * float(flow[row, :stop].sum(dtype=np.float64))
            for row, sign in boundary["rows"]
        ) / 60.0


def _dashboard_block(reader, model, times, metadata, upstream, valve_types, events, carry, ranges):
    """Read each table once within this window. Keep only prefix sums between windows."""
    cache = {}

    def read(table, group="results"):
        if table not in cache:
            cache[table] = reader.read(table, group)
        return cache[table]

    outlets = metadata["fixture_ids"]
    links = [link["id"] for link in model["links"]]
    pipes = [link for link in model["links"] if link["kind"] == "pipe"]
    names = [pipe["id"] for pipe in pipes]
    heaters = [link["id"] for link in model["links"] if link["kind"] == "heater"]
    tables = {
        "temp": ("Link Temperature (C)", links),
        "flow": ("Link Flow (L_min)", links),
        "velocity": ("Link Velocity (m_s)", links),
        "rj": ("Radial Heat Transferred (J)", names),
        "net": ("Net Heat Change in Pipes (J)", names),
        "heater": ("Heater Heat Added (J)", heaters),
        "nt": ("Node Temperature (C)", outlets),
        "demand": ("Node Demand (L_min)", outlets),
        "pressure": ("Node Pressure (m)", outlets),
        "head": ("Node Head (m)", outlets),
    }
    status_ids = (
        list(valve_types)
        + [p["id"] for p in model["pumps"]]
        + [p["id"] for p in pipes if p.get("checkValve")]
    )
    if status_ids:
        cache["Link Status"] = reader.read("Link Status", columns=status_ids)
    devices = _device_reports(read, model, times, upstream, valve_types)
    coords = {name: i for i, name in enumerate(links)}
    pipe_rows = [coords[name] for name in names]
    columns = {}
    descriptors = {}
    for key, (table, fields) in tables.items():
        node = key in ("nt", "pressure", "demand", "head")
        count = len(outlets) if node else len(links)
        out = np.full((count, len(times)), np.nan, dtype="<f8")
        low = high = 0.0
        if fields:
            frame = read(table, "heat" if key in ("rj", "net", "heater") else "results")
            if not np.array_equal(frame.index, times) or not set(fields) <= set(frame.columns):
                raise ValueError(f"Unexpected reports or IDs in {table}")
            values = frame[fields]
            v = values.values.T.astype("<f8")
            if not np.isfinite(v).all():
                raise ValueError(f"Missing or nonfinite values in {table}")
            if key == "pressure":
                v *= metadata["pressure_reporting_kPa_per_m"]
            out[list(range(count)) if node else [coords[name] for name in fields]] = v
            low, high = float(v.min()), float(v.max())
        columns[key] = out
        descriptors[key] = [count, low, high]
        cache.pop(table, None)

    # The map uses a single colour scale for the entire time domain. Retain
    # the earliest time of tied peaks, including peaks beyond the opening block.
    flow = np.abs(columns["flow"][pipe_rows])
    moving = flow > 2e-8 * 60000
    lengths = np.array([p["length_m"] for p in pipes])[:, None]
    stats = {
        "temp": columns["temp"][pipe_rows],
        "flow": np.where(moving, flow, 0.0),
        "velocity": np.where(moving, np.abs(columns["velocity"][pipe_rows]), 0.0),
        # The saved radial joules cover exactly one second. Exclude time zero.
        "rw": -columns["rj"][pipe_rows] / lengths,
    }
    for key, values in stats.items():
        if key == "rw" and times[0] == 0:
            values = values[:, 1:]
        low, high = ranges.get(key, (float("inf"), -float("inf")))
        ranges[key] = [min(low, float(values.min())), max(high, float(values.max()))]
        if key in ("flow", "velocity"):
            layer = "maxFlow" if key == "flow" else "maxV"
            for pipe, line, j in zip(pipes, values, values.argmax(axis=1)):
                if line[j] > pipe["values"].get(layer, -1.0):
                    pipe["values"][layer] = float(line[j])
                    pipe["times"][layer] = times[j] if line[j] > 0 else None

    # Prefixes exclude this block. A first-row interval at t > 0 belongs
    # to this block, even when its start is the previous block's last report.
    details = {key: values.tolist() for key, values in carry.items()}
    # Heat reports index the preceding interval. Flow reports index the following one.
    if model.get("heaterBoundaries"):
        _add_boundary_volumes(
            model["heaterBoundaries"], columns["flow"], times, metadata["duration_s"], carry["volumeL"]
        )
    pipe_index = {name: i for i, name in enumerate(names)}
    corrections = []
    for j, t in enumerate(times):
        if not t:
            continue
        heat = columns["rj"][pipe_rows, j]
        carry["gainJ"] += np.maximum(-heat, 0)
        carry["lossJ"] += np.maximum(heat, 0)
        for name, joules in events.get(t, {}).items():
            i = pipe_index[name]
            corrections.append([i * len(times) + j, joules])
            carry["gainJ"][i] += joules
            carry["lossJ"][i] += joules
        for name in heaters:
            i = coords[name]
            carry["heaterJ"][i] += columns["heater"][i, j]
    details["cancelJ"] = corrections
    return descriptors, devices, details, np.concatenate(list(columns.values()), axis=0)


def _pack_history_block(values, devices, details):
    """Losslessly XOR consecutive binary64 samples, then group equal byte positions."""
    encoded = values.view("<u8").copy()
    encoded[:, 1:] ^= values[:, :-1].view("<u8")
    raw = encoded.view("uint8").reshape(-1, 8).T.tobytes()
    header = _dashboard_bytes(dict(devices=devices, details=details))
    body = len(header).to_bytes(4, "little") + header + raw
    return gzip.compress(body, compresslevel=3, mtime=0), len(body)


def export_dashboard(spec, output, *, block_reports=360, note=print, heater_boundaries=None):
    """Export a generic single-case HTML and, for long runs, a seekable history.

    The HTML contains whole-run maps, the surface distribution when saved and
    the opening block. Every later report is available with the matching file.
    One-second streamed assessment reports are required by this viewer.
    Optional heater_boundaries maps fresh, bypass, outlet or distribution
    to {link_id: 1 or -1}. Count each parallel path once at each boundary.
    """
    from .results import _ResultReader, _radial_reversals
    from dataclasses import replace

    if type(block_reports) is not int or not 2 <= block_reports <= 3600:
        raise ValueError("Select between 2 and 3600 reports per block.")
    run = Path(spec.run)
    record = json.loads((run / "run_summary.json").read_text(encoding="utf-8-sig"))
    md = dict(record["metadata"])
    md.setdefault("fixture_ids", record.get("coupled", {}).get("fixture_ids", []))
    md.setdefault("pressure_reporting_kPa_per_m", KPA_PER_METRE)
    duration = md["duration_s"]
    if (
        md["time_step_s"] != 1
        or duration < 1
        or int(duration) != duration
        or not (run / "chunks.jsonl").is_file()
    ):
        raise ValueError("Choose a completed one-second streamed result with indicators.")
    total = int(duration) + 1
    output = Path(output)
    if output.suffix.lower() != ".html":
        raise ValueError("Use an HTML output file.")
    history = output.with_suffix(".thapps")
    if history.exists() or output.exists():
        raise FileExistsError(f"Choose a fresh dashboard name for {output.name}.")
    model, summary, _ = load_case(
        replace(spec, radial=True, series_nodes=(), series_links=(), series_window_s=None)
    )
    pipes = [link for link in model["links"] if link["kind"] == "pipe"]
    model["heaterBoundaries"] = _heater_boundaries(model, heater_boundaries)
    if not pipes or not all("fixedTreatment" in p["values"] for p in pipes):
        raise ValueError("The dashboard requires fixed-location TLRP records.")
    surface, buffer = _dashboard_surface(run, pipes)
    if surface["duration"] != duration:
        raise ValueError("Inconsistent report duration.")
    pipe_ids = {p["id"] for p in pipes}
    events = _radial_reversals(run, pipe_ids, summary)
    with (run / "indicators/indicator_pipe_map.csv").open(encoding="utf-8-sig") as f:
        index = {row["ID"]: row for row in csv.DictReader(f)}
    ages = [float(index[p["id"]]["water_age_mean_final_s"]) for p in pipes]
    upstream, valve_types = _device_connections(Path(spec.inp), model)
    metrics = {k: dict(v) for k, v in METRICS.items() if not k.startswith("lr")}
    metrics["fixedTreatment"] = dict(label="TLRP · inner surface", unit="log₁₀")
    for key, (label, field, _) in RADIAL_LAYERS.items():
        metrics[key] = dict(label=label, unit="W/m" if field.endswith("_W_per_m") else "kWh/m")
    # Limit the uncompressed numeric payload independently of the plot guard.
    width = 8 * (6 * len(model["links"]) + 4 * len(md["fixture_ids"]))
    block = min(block_reports, (24 * 1024**2) // max(1, width))
    if block < 2:
        raise ValueError("A single block would exceed the viewer memory budget.")
    ranges = {}
    carry = dict(
        gainJ=np.zeros(len(pipes)),
        lossJ=np.zeros(len(pipes)),
        heaterJ=np.zeros(len(model["links"])),
        volumeL=np.zeros(len(model["heaterBoundaries"])),
    )
    directory = []
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as staging:
        stage = Path(staging)
        with (stage / history.name).open("wb") as stream:
            # Reuse the checked chunk directory. Only cache decoded tables from one block.
            index_reader = _ResultReader(run, record, None, None)
            parts = index_reader._parts("chunks.jsonl")
            for start in range(0, total, block):
                times = list(range(start, min(total, start + block)))
                reader = _ResultReader(run, record, start, times[-1])
                reader.ranges["chunks.jsonl"] = [
                    (offset, part)
                    for offset, part in parts
                    if part["end_time_s"] >= start and offset <= times[-1]
                ]
                descriptors, devices, details, values = _dashboard_block(
                    reader, model, times, md, upstream, valve_types, events, carry, ranges
                )
                if start == 0:
                    first = dict(
                        times=times,
                        descriptors=descriptors,
                        savedDetails=dict(endAgeS=ages, **details),
                    )
                    payload = dict(
                        series=values.tobytes(), devices=devices, surface=buffer, profiles=b""
                    )
                if total > block:
                    body, size = _pack_history_block(values, devices, details)
                    directory.append(
                        [stream.tell(), len(body), size, hashlib.sha256(body).hexdigest()]
                    )
                    stream.write(body)
                if note and (start == 0 or times[-1] == total - 1 or (start // block) % 30 == 0):
                    note(
                        f"{spec.label} · {times[-1] + 1:,}/{total:,} reports · {stream.tell() / 1024**2:,.1f} MiB"
                    )
        for key, layer in [("gainJ", "heatIn"), ("lossJ", "heatOut")]:
            expected = [p["values"][layer] * 3600000 * p["length_m"] for p in pipes]
            if not np.allclose(expected, carry[key], rtol=1e-9, atol=1e-6):
                raise ValueError("Radial prefix sums disagree with the whole-run map.")
        descriptor = None
        if directory:
            descriptor = dict(
                file=history.name,
                blocks=directory,
                block=block,
                bytes=(stage / history.name).stat().st_size,
            )
        model["finalVolumesL"] = carry["volumeL"].tolist()
        payload["model"] = dict(
            **first,
            network=model,
            metrics=metrics,
            outlets=md["fixture_ids"],
            surface=surface,
            kPaPerMetre=md["pressure_reporting_kPa_per_m"],
            clockStart=md.get("clock_start"),
            history=descriptor,
            scales=ranges,
        )
        template = Path(__file__).with_name("assets") / "network_dashboard.html"
        text = template.read_text(encoding="utf-8").replace(
            "__MAP_COLOURS__", template.with_name("map_colours.js").read_text(encoding="utf-8")
        )
        for key, data in payload.items():
            placeholder = "{{" + key + ".b64}}"
            if text.count(placeholder) != 1:
                raise ValueError(f"Missing dashboard field {key}")
            blob = gzip.compress(_dashboard_bytes(data), compresslevel=4, mtime=0)
            text = text.replace(placeholder, base64.b64encode(blob).decode("ascii"))
        (stage / output.name).write_text(text, encoding="utf-8")
        if directory:
            (stage / history.name).replace(history)
        (stage / output.name).replace(output)
    return output


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--case", nargs=3, metavar=("LABEL", "RUN", "INP"), required=True)
    p.add_argument(
        "--radial", action="store_true", help="Read one-second heat chunks for six radial layers"
    )
    p.add_argument("--geometry", type=Path)
    p.add_argument("--equipment", type=Path)
    p.add_argument("--map-units-per-metre", type=float)
    p.add_argument("--start-weekday")
    p.add_argument("--start-seconds", type=int, default=0)
    p.add_argument("--node", action="append", default=[], help="Node series ID (repeatable)")
    p.add_argument("--link", action="append", default=[], help="Link series ID (repeatable)")
    p.add_argument(
        "--window",
        type=float,
        nargs=2,
        metavar=("START_S", "END_S"),
        help="Inclusive elapsed seconds for --node and --link plots",
    )
    p.add_argument("--output", type=Path, required=True)
    p.add_argument(
        "--dashboard", action="store_true", help="Export the full offline dashboard and history"
    )
    p.add_argument("--block-reports", type=int, help="Maximum reports in a history block")
    p.add_argument("--heater-boundaries", type=Path, help="JSON link sets for the heater flow table")
    args = p.parse_args()
    label, run, inp = args.case
    if args.dashboard:
        if args.node or args.link or args.window or args.start_weekday or args.start_seconds:
            p.error("The full dashboard uses all saved reports and the recorded start time.")
        spec = Case(label, Path(run), Path(inp), args.geometry, args.equipment, args.map_units_per_metre)
        block = args.block_reports if args.block_reports is not None else 360
        boundaries = (
            json.loads(args.heater_boundaries.read_text(encoding="utf-8-sig"))
            if args.heater_boundaries else None
        )
        print(export_dashboard(spec, args.output, block_reports=block, heater_boundaries=boundaries))
        return
    if args.block_reports is not None or args.heater_boundaries:
        p.error("Use --block-reports and --heater-boundaries with --dashboard.")
    print(
        export_map(
            run,
            inp,
            args.output,
            label=label,
            geometry=args.geometry,
            radial=args.radial,
            series_nodes=args.node,
            series_links=args.link,
            series_window_s=args.window,
            equipment=args.equipment,
            map_units_per_metre=args.map_units_per_metre,
            start_weekday=args.start_weekday,
            start_seconds=args.start_seconds,
        )
    )


if __name__ == "__main__":
    main()
