"""Rebuild the school maps or export individual dashboards from completed assessments."""

import argparse
from hashlib import sha256
import csv
import json
import math
import re
import sys
from bisect import bisect_left, bisect_right
from collections import defaultdict
from html import escape
from io import StringIO
from operator import itemgetter
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

MAPS = Path(__file__).resolve().parent
SCHOOL = MAPS.parent
TEMPLATES = MAPS / "templates"
CHECKOUT = SCHOOL.parents[1]
if (CHECKOUT / "thapps").is_dir():
    sys.path.insert(0, str(CHECKOUT))

from thapps.inputs import describe_heaters, load_network_properties
from examples.school.school_example_utilities.cases import solver_hashes, resolve_settings

LABELS = ("S0", "S1", "S2", "S3", "S4X", "S5X", "S6X")
RADIAL = {
    "heatCumIn": ("Q_in_kWh_per_m", "Q_in_last_gain_s"),
    "heatCumOut": ("Q_out_kWh_per_m", "Q_out_last_loss_s"),
    "heatCumGross": ("Q_gross_kWh_per_m", "Q_gross_last_exchange_s"),
    "heatPeakGain": ("peak_gain_W_per_m", "peak_gain_time_s"),
    "heatPeakLoss": ("peak_loss_W_per_m", "peak_loss_time_s"),
    "heatPeakGross": ("peak_gross_W_per_m", "peak_gross_time_s"),
}
# Transported TLRP belongs to the history governing the chosen TWBE peak.
# Keep these fields on the link, separate from the selectable map metrics.
PAIRED_TLRP = {
    "lrD": ("D_peak_TLRP_D_log10", "bulkD"),
    "lrFullD": ("D_peak_TLRP_full_log10", "bulkD"),
    "lrSrc": ("src_peak_TLRP_D_log10", "bulkSrc"),
    "lrFullSrc": ("src_peak_TLRP_full_log10", "bulkSrc"),
}


def _add_paired_tlrp(row, values, times):
    for field, (column, peak) in PAIRED_TLRP.items():
        values[field] = number(row[column])
        times[field] = times[peak]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def read_table(path):
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    by_id = {row["ID"]: row for row in rows}
    if not rows or len(rows) != len(by_id):
        raise ValueError(f"Expected distinct model link IDs in {path}.")
    return by_id


def number(value):
    if value in (None, ""):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def point(node):
    return [node[f"{axis}_m"] for axis in "xyz"]


def ends(link, points):
    return [points[link[key]] for key in ("from_node", "to_node")]


def terminal_cold_feeds(nodes, links, domains):
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for identifier in domains:
        link = links[identifier]
        incoming[link["to_node"]].append(link)
        outgoing[link["from_node"]].append(link)
    feeds = {}
    for port in sorted(n["ID"] for n in nodes if n["ID"].startswith("CIN_TMV_LOCAL_")):
        group = port.rsplit("_", 1)[-1]
        routes = {f"group_{group}_cold_approach", f"group_{group}_cold_feed"}
        node, path, seen = port, [], {port}
        while len(incoming[node]) == 1 and (node == port or len(outgoing[node]) == 1):
            link = incoming[node][0]
            if link["route"] not in routes or domains[link["ID"]] != "hot_water_distribution":
                break
            path.append(link["ID"])
            node = link["from_node"]
            if node in seen:
                raise ValueError(f"Loop in the terminal cold feed to {port}.")
            seen.add(node)
        if path:
            feeds[port] = {"tee": node, "links": list(reversed(path))}
    return feeds


def model(case):
    import wntr

    inputs = SCHOOL / "inputs" / case.lower()
    geometry = read_json(MAPS / "layouts" / f"{case.lower()}.json")
    links = {row["ID"]: row for row in geometry["links"]}
    nodes = geometry["nodes"]
    points = {row["ID"]: point(row) for row in nodes}
    workbook = load_network_properties(inputs / "network_properties_assessment.xlsx")
    pipes = workbook.pipes
    active = pipes[pipes.element_type.isin(("pipe", "heater"))]
    wn = wntr.network.WaterNetworkModel(str(inputs / "network.inp"))
    domains = resolve_settings(wn, workbook, case)[0].domains
    if set(active.index) != set(domains) or not set(active.index) <= set(wn.pipe_name_list):
        raise ValueError(f"{case}: check the workbook, INP and domain IDs.")
    heaters, ordered = [], []
    for identifier in wn.pipe_name_list:
        if identifier not in domains:
            continue
        geom = links[identifier]
        inp = wn.get_link(identifier)
        if (geom["from_node"], geom["to_node"]) != (inp.start_node_name, inp.end_node_name) or any(
            not math.isclose(a, b, rel_tol=0, abs_tol=1e-8)
            for a, b in [(geom["length_m"], inp.length), (geom["diameter_m"], inp.diameter)]
        ):
            raise ValueError(f"{case}: INP and geometry disagree at {identifier}.")
        if active.loc[identifier, "element_type"] == "heater":
            heaters.append(geom)
        ordered.append(identifier)
    shells = describe_heaters(heaters, points)
    return {
        "order": ordered,
        "geometry": links,
        "nodes": nodes,
        "points": points,
        "domains": domains,
        "kind": active.element_type.to_dict(),
        "insulation": (1000 * active.e_insulator_m).to_dict(),
        "heaters": shells,
        "terminal_cold_feeds": terminal_cold_feeds(nodes, links, domains),
    }


def shared_sections(old, new):
    """Partition both drawings at the ends of all collinear pipes, in metres.

    A section belongs to both designs only if it has the same two endpoints
    in 3D after subdivision. A crossing or a single common end is insufficient.
    Coordinates are rounded only for this comparison, never in the models.
    """
    neighbours = defaultdict(set)
    pipes = []
    for side, links in enumerate((old, new)):
        for identifier, link in links.items():
            a, b = (tuple(round(x, 9) for x in point) for point in link[0])
            if a == b:
                raise ValueError(f"Zero-length design link {identifier}.")
            neighbours[a].add(b)
            neighbours[b].add(a)
            pipes.append((side, identifier, a, b))

    # Search along the greatest span. This also handles vertical and oblique pipes.
    axes = [sorted(neighbours, key=itemgetter(k)) for k in range(3)]
    sections = defaultdict(lambda: ([], []))
    for side, identifier, a, b in pipes:
        k = max(range(3), key=lambda j: abs(b[j] - a[j]))
        if a[k] > b[k]:
            a, b = b, a
        slope = tuple((y - x) / (b[k] - a[k]) for x, y in zip(a, b))

        def on_line(point):
            offset = point[k] - a[k]
            return all(abs(x + offset * d - y) <= 1e-8 for x, d, y in zip(a, slope, point))

        # Only a collinear neighbour can start or end a shared stretch here.
        points = axes[k]
        start = bisect_right(points, a[k], key=itemgetter(k))
        stop = bisect_left(points, b[k], key=itemgetter(k))
        cuts = [a]
        for point in points[start:stop]:
            if on_line(point) and any(on_line(q) for q in neighbours[point]):
                cuts.append(point)
        cuts.append(b)
        for left, right in zip(cuts, cuts[1:]):
            key = tuple(sorted((left, right)))
            sections[key][side].append(identifier)

    for segment, (before, after) in sections.items():
        # On coincident runs, reserve exact IDs first. Never guess between
        # multiple pipes on the same centreline, or count a section twice.
        for identifier in sorted(set(before).intersection(after)):
            before.remove(identifier)
            after.remove(identifier)
            yield identifier, identifier, segment
        if before and after:
            if len(before) != 1 or len(after) != 1:
                raise ValueError(f"Ambiguous coincident pipes at {segment}: {before}, {after}")
            yield before[0], after[0], segment
        else:
            for identifier in before:
                yield identifier, None, segment
            for identifier in after:
                yield None, identifier, segment


def pairs(cases):
    """Compare consecutive designs along physical sections, independent of the mesh."""
    comparisons = []
    labels = tuple(cases)
    attributes = ("diameter", "insulation", "domain")
    for earlier, later in zip(labels, labels[1:]):
        old, new = cases[earlier]["links"], cases[later]["links"]
        rows = []
        summary = dict.fromkeys(("matched", "routeOld", "routeNew", *attributes), 0)
        metres = dict.fromkeys(summary, 0.0)
        for old_id, new_id, segment in shared_sections(old, new):
            flags = []
            if old_id is None:
                kind = "routeNew"
            elif new_id is None:
                kind = "routeOld"
            else:
                kind = "matched"
                flags = [
                    field for i, field in enumerate(attributes, 1)
                    if old[old_id][i] != new[new_id][i]
                ]
            length = math.dist(*segment)
            for field in (kind, *flags):
                summary[field] += 1
                metres[field] += length
            rows.append([old_id, new_id, flags, segment])
        summary["metres"] = {key: round(value, 9) for key, value in metres.items()}
        comparisons.append({"old": earlier, "new": later, "rows": rows, "summary": summary})
    return comparisons


def bounds(coordinates, padding):
    return [[min(axis) - padding, max(axis) + padding] for axis in zip(*coordinates)]


def design_data(models, include_s7x=False):
    cases = {}
    for case, data in models.items():
        rows = {}
        for identifier in data["order"]:
            if data["kind"][identifier] != "pipe":
                continue
            link = data["geometry"][identifier]
            rows[identifier] = [
                ends(link, data["points"]),
                round(1000 * link["diameter_m"], 6),
                round(data["insulation"][identifier], 6),
                data["domains"][identifier],
                link["route"],
                link["length_m"],
            ]
        cases[case] = {"links": rows, "tanks": data["heaters"]}
    if include_s7x:
        # The supplementary run uses the S3 physical inputs and follows S6X.
        cases["S7X"] = cases["S3"]
    points = [p for case in cases.values() for link in case["links"].values() for p in link[0]]
    return {"cases": cases, "pairs": pairs(cases), "bounds": bounds(points, 2)}


def design_sections_csv(design):
    """Write each compared portion once, including the IDs of the original links."""
    file = StringIO(newline="")
    writer = csv.writer(file)
    fields = ("link_id", "route", "domain", "internal_diameter_mm", "insulation_mm")
    writer.writerow([
        "earlier", "later", "coverage", "section_length_m",
        "x1_m", "y1_m", "z1_m", "x2_m", "y2_m", "z2_m",
        *(f"{side}_{key}" for side in ("earlier", "later") for key in fields),
        "internal_diameter_changed", "insulation_changed", "domain_changed",
    ])
    for pair in design["pairs"]:
        earlier, later = pair["old"], pair["new"]
        for a, b, flags, segment in pair["rows"]:
            status = "later_only" if a is None else "earlier_only" if b is None else "shared"
            row = [earlier, later, status, round(math.dist(*segment), 9), *segment[0], *segment[1]]
            for case, identifier in ((earlier, a), (later, b)):
                if identifier is None:
                    row.extend([None] * len(fields))
                else:
                    link = design["cases"][case]["links"][identifier]
                    row.extend([identifier, link[4], link[3], link[1], link[2]])
            for field in ("diameter", "insulation", "domain"):
                row.append(int(field in flags) if status == "shared" else None)
            writer.writerow(row)
    return file.getvalue()


def performance_case(case, data, result, settings, *, radial=None):
    from thapps.heat_loss import reduce_radial

    summary = read_json(result / "indicator_summary.json")
    if summary["parameters"].get("fixed_location_temperature") != "inner_surface":
        raise ValueError(f"{case}: this map requires the wetted-surface assessment.")
    duration = summary["duration_s"]
    if not summary["complete"] or summary["report_frames"] != duration + 1:
        raise ValueError(f"{case}: performance maps require a complete 1 s result.")
    rows = read_table(result / "indicator_pipe_map.csv")
    if set(rows) != set(data["domains"]):
        raise ValueError(f"{case}: indicator rows do not cover the model links.")
    pipe_lengths = {
        k: float(row["length_m"]) for k, row in rows.items() if row["thermal_kind"] == "pipe"
    }
    if radial is None:
        radial = reduce_radial(result.parent, case, pipe_lengths, duration).to_dict("index")
    if set(radial) != set(pipe_lengths):
        raise ValueError(f"{case}: radial rows do not cover the physical pipes.")
    upstream = {
        identifier for feed in data["terminal_cold_feeds"].values() for identifier in feed["links"]
    }
    links = []
    metrics = settings["metrics"]
    for identifier, row in rows.items():
        geo = data["geometry"][identifier]
        domain = data["domains"][identifier]
        kind = data["kind"][identifier]
        length = float(row["length_m"])
        diameter = float(row["internal_diameter_m"])
        if (
            domain != row["domain"]
            or kind != row["thermal_kind"]
            or not math.isclose(length, geo["length_m"], abs_tol=1e-8, rel_tol=0)
            or not math.isclose(diameter, geo["diameter_m"], abs_tol=1e-8, rel_tol=0)
        ):
            raise ValueError(f"{case}: result and model differ at {identifier}.")
        values, times = {}, {}
        insulation = data["insulation"][identifier]
        for metric, details in metrics.items():
            if metric == "domain":
                value, time = settings["domains"].index(domain), None
            elif metric == "insulation":
                value, time = insulation, None
            elif metric in RADIAL:
                heat = radial.get(identifier)
                if heat and not math.isclose(
                    length, float(heat["length_m"]), abs_tol=1e-8, rel_tol=0
                ):
                    raise ValueError(f"{case}: radial result length differs at {identifier}.")
                field, stamp = RADIAL[metric]
                value, time = (number(heat[field]), number(heat[stamp])) if heat else (None, None)
            else:
                field, stamp = details["field"], details.get("time")
                value = number(row[field])
                if value is not None:
                    value /= details.get("scale", 1)
                time = number(row[stamp]) if stamp else duration
            values[metric], times[metric] = value, time
        _add_paired_tlrp(row, values, times)
        a, b = geo["from_node"], geo["to_node"]
        links.append(
            {
                "id": identifier,
                "a": a,
                "b": b,
                "points": ends(geo, data["points"]),
                "domain": domain,
                "length_m": length,
                "diameter_mm": 1000 * diameter,
                "route": geo["route"],
                "group": geo.get("group"),
                "kind": kind,
                "values": values,
                "times": times,
                "local_tmv_only": identifier in upstream,
                "paired_minimum_at_peak": {
                    "bulkD": number(row["D_peak_TWBE_D_min_at_peak_s"]),
                    "bulkSrc": number(row["src_peak_TWBE_src_min_at_peak_s"]),
                },
                "paired_at_peak": {
                    "bulkD": {"alternative_s": number(row["D_peak_TWBE_src_s"])},
                    "bulkSrc": {"alternative_s": number(row["src_peak_TWBE_D_s"])},
                },
                "insulation_mm": insulation,
            }
        )
    nodes = [
        dict(
            zip(
                ("id", "label", "x", "y", "z", "role", "group"),
                (n["ID"], n["ID"], *point(n), n["role"], n.get("group")),
            )
        )
        for n in data["nodes"]
    ]
    pumps = [
        {"id": key, "point": [(p + q) / 2 for p, q in zip(*ends(g, data["points"]))]}
        for key, g in data["geometry"].items()
        if g["element_type"] == "pump"
    ]
    case_data = {
        "label": case,
        "basecase": case,
        "nodes": nodes,
        "links": links,
        "heaters": data["heaters"],
        "tanks": data["heaters"],
        "pumps": pumps,
        "terminal_cold_feeds": data["terminal_cold_feeds"],
        "run_status": "PASS_COUPLED",
    }
    if case == "S7X":
        case_data.update(comparison_reference="S6X", input_model="S3")
    return case_data, summary


def validate_batch(directory):
    """Refuse incomplete results and runs from other input files or settings."""
    status = read_json(directory / "batch_status.json")
    if not (
        status.get("all_complete")
        and status.get("duration_s") == 432000
        and status.get("time_step_s") == 1
        and status.get("clock_start") == "Thursday 06:00"
        and status.get("completed") == {case: True for case in LABELS}
    ):
        raise ValueError(
            "Select one completed seven-case, five-day assessment at one-second resolution."
        )
    current = tuple(
        sha256((SCHOOL / f).read_bytes()).hexdigest()
        for f in ("config.py", "school_example_utilities/cases.py", "assessment/run.py")
    )
    version = solver_hashes()
    if status.get("solver_sha256") != version:
        raise ValueError("Select the THAPPS source recorded for this assessment.")
    batch_scripts = None
    for case in LABELS:
        result = directory / case / "run"
        metadata = read_json(result / "run_summary.json")["metadata"]
        if not (
            metadata["case"] == case
            and metadata["scenario"] == "assessment"
            and metadata["clock_start"] == status["clock_start"]
            and metadata["complete"]
            and metadata["duration_s"] == status["duration_s"]
            and metadata["time_step_s"] == 1
        ):
            raise ValueError(f"{case} does not match the assessment batch.")
        root = SCHOOL / "inputs" / case.lower()
        expected = dict(
            inp=root / "network.inp",
            network_properties=root / "network_properties_assessment.xlsx",
            physical_properties=root.parent / "physical_properties.xlsx",
        )
        recorded = metadata["input_files"]
        if metadata.get("solver_sha256") != version:
            raise ValueError(f"{case}: the solver differs from the selected batch.")
        keys = ("settings", "runner", "workflow")
        scripts = tuple(recorded[k]["sha256"] for k in keys)
        if scripts != current:
            raise ValueError(f"{case}: load the matching school scripts for these results.")
        if batch_scripts is not None and scripts != batch_scripts:
            raise ValueError(f"{case}: the selected batch mixes school script versions.")
        batch_scripts = scripts
        for key, path in expected.items():
            if sha256(path.read_bytes()).hexdigest() != metadata["input_files"][key]["sha256"]:
                raise ValueError(f"{case}: {path.name} differs from the file used for this batch.")


def performance_data(models, directory, settings, *, include_s7x=False):
    validate_batch(directory)
    cases, summaries = {}, {}
    for case in LABELS:
        source = directory / case / "run/indicators"
        cases[case], summaries[case] = performance_case(case, models[case], source, settings)
    if include_s7x:
        # Check the supplementary folder as well as the seven primary cases.
        from types import SimpleNamespace

        _dashboard_sources(SimpleNamespace(
            batch=directory, source_root=None, include_s7x=True, allow_short=False,
        ))
        source = directory / "supplementary/S7X/run/indicators"
        cases["S7X"], summaries["S7X"] = performance_case("S7X", models["S3"], source, settings)
    return performance_payload(cases, summaries, settings), summaries


def performance_payload(cases, summaries, settings):
    """Share one colour range across all configurations, including any supplementary case."""
    if tuple(cases) not in (LABELS, LABELS + ("S7X",)) or tuple(cases) != tuple(summaries):
        raise ValueError("Expected S0 through S6X, optionally followed by S7X.")
    durations = {summary["duration_s"] for summary in summaries.values()}
    if durations != {432_000}:
        raise ValueError(
            "Use complete five-day assessments for the school performance maps."
        )
    links = [link for case in cases.values() for link in case["links"]]
    for metric, details in settings["metrics"].items():
        values = [link["values"][metric] for link in links if link["values"][metric] is not None]
        details["range"] = [
            min(values) if metric == "temperature" and values else 0,
            max(values, default=0) or 1,
        ]
    coverage = {
        case: {
            "known": sum(l["values"]["temperature"] is not None for l in v["links"]),
            "total": len(v["links"]),
        }
        for case, v in cases.items()
    }
    payload = {
        "metrics": settings["metrics"],
        "views": settings["views"],
        "start_clock_s": 21600,
        "day_names": ["Thursday", "Friday", "Saturday", "Sunday", "Monday", "Tuesday", "Wednesday"],
        "duration_s": 432_000,
        "cases": cases,
        "temperature_coverage": coverage,
    }
    return payload


def performance_slots(payload, summaries, directory, *, records=None):
    rows, notes, slots = [], [], {}
    hours = 3600
    limits = {x["parameters"]["hot_tlrp_limit_log10_per_day"] for x in summaries.values()}
    if len(limits) != 1:
        raise ValueError("The comparison needs a common hot-water screening limit.")
    limit = limits.pop()
    for marker in ("__DAILY_LIMIT__", "__DAILY_LABEL__", "__DAILY_VALUE__"):
        slots[marker] = f"{float(limit):g}"
    for case, summary in summaries.items():
        scaled = [
            summary["E_ext_J"] / 3.6e6,
            summary["E_H_J"] / 3.6e6,
            summary["E_pump_net_J"] / hours,
            summary["Q_r_in_J"] / 3.6e6,
            summary["Q_r_out_J"] / 3.6e6,
            summary["Q_r_gross_J"] / 3.6e6,
            summary["L_sum_D_m"],
            summary["T_CW_max_C"],
            summary["TWPE_cold_max_s"] / hours,
            summary["TWPE_hot_max_s"] / hours,
            summary["TWBE_cold_max_s"] / hours,
            summary["TWBE_hot_max_s"] / hours,
        ]
        screened = [
            x["values"]["wall"]
            for x in payload["cases"][case]["links"]
            if x["domain"] == "hot_water_distribution"
            and x["values"]["fixedTreatment"] is not None
            and x["values"]["fixedTreatment"] < limit * (summary["duration_s"] / 86400)
            and x["values"]["wall"] is not None
        ]
        reported = summary["TWPE_hot_screened_max_s"]
        if (reported is None) != (not screened) or (
            screened and not math.isclose(max(screened), reported / hours, abs_tol=1e-8)
        ):
            raise ValueError(f"{case}: screened TWPE disagrees with the per-link results.")
        hot = f"{max(screened):.2f}" if screened else "N/A"
        formatted = [f"{value:.2f}" for value in scaled]
        formatted.insert(9, hot)
        rows.append(
            f"<tr><td>{case}</td>" + "".join(f"<td>{value}</td>" for value in formatted) + "</tr>"
        )
        folder = directory / "supplementary" if case == "S7X" else directory
        record = (read_json(folder / case / "run/run_summary.json")
                  if records is None else records[case])
        diagnostics = record["summary"]
        warning = sum(record["coupled"].get("warning_counts", {}).values())
        pressure = diagnostics.get("fixture_pressure_reported_min_failures", "N/A")
        velocity = diagnostics.get("pipe_velocity_reported_peak_flags", "N/A")
        payload["cases"][case]["run_status"] = diagnostics.get("model_status", "COMPLETED")
        notes.append(
            f"<p><b>{case}</b> · "
            f"Maximum TWPE, cold / screened hot: {scaled[8]:.2f} / {hot} eq. h<br>"
            f"Maximum distribution-referenced TWBE, cold / hot: {scaled[10]:.3f} / "
            f"{scaled[11]:.3f} eq. h<br>Operational fixture pressure flags: {pressure} · "
            f"pipe velocity flags: {velocity} · native warnings: {warning}</p>"
        )
    slots["__SUMMARY_NOTES__"] = "".join(notes)
    slots["__SUMMARY_ROWS__"] = "".join(rows)
    run_name = escape(directory.name)
    slots["__RUN_STATUS__"] = (
        f"<strong>Completed five-day assessment</strong> · {run_name}. All {len(summaries)} configurations completed."
    )
    return slots


def build(kind, payload, slots=None):
    page = (TEMPLATES / f"{kind}.html.in").read_text(encoding="utf-8")
    replacements = dict(slots or {})
    if kind == "performance":
        include_extra = "S7X" in payload["cases"]
        page = re.sub(
            r"<!--extra-start-->(.*?)<!--extra-end-->", r"\1" if include_extra else "",
            page, flags=re.DOTALL,
        )
        last = "S7X" if include_extra else "S6X"
        replacements.update(__LAST_PRESET__=last, __LAST_CASE__=last)
        replacements["__MAP_COLOURS__"] = (
            CHECKOUT / "thapps/assets/map_colours.js"
        ).read_text(encoding="utf-8")
    replacements["__MAP_STYLE__"] = (TEMPLATES / "network_style.css").read_text(encoding="utf-8")
    replacements["__MAP_VIEW__"] = (TEMPLATES / "network_view.js").read_text(encoding="utf-8")
    replacements["__MAP_DATA__"] = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).replace("</", "<\\/")
    for marker, content in replacements.items():
        if page.count(marker) != 1:
            raise ValueError(f"Missing or duplicate {marker} in the {kind} template.")
        page = page.replace(marker, content, 1)
    return page


def publish(directory, files):
    directory.mkdir(parents=True, exist_ok=True)
    for name, page in files.items():
        pending = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", dir=directory, delete=False
            ) as output:
                pending = Path(output.name)
                output.write(page)
            path = directory / name
            pending.replace(path)
            print(f"Wrote {path}", flush=True)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)


def _dashboard_sources(args):
    """Verify each saved case using the exact source snapshot recorded by the batch."""
    root = (args.source_root or CHECKOUT).resolve()
    school = root / "examples" / "school"
    version = {
        p.name: sha256(p.read_bytes()).hexdigest() for p in sorted((root / "thapps").glob("*.py"))
    }
    directory = args.batch.resolve()
    if not version or not school.is_dir():
        raise ValueError("Select the THAPPS folder containing the recorded source and examples.")
    groups = [(directory, LABELS)]
    if args.include_s7x:
        groups.append((directory / "supplementary", ("S7X",)))
    sources = []
    duration = None
    for path, labels in groups:
        status = read_json(path / "batch_status.json")
        if duration is None:
            duration = status["duration_s"]
        if not (
            status.get("all_complete")
            and status.get("completed") == {k: True for k in labels}
            and status.get("duration_s") == duration
            and status.get("time_step_s") == 1
            and status.get("clock_start") == "Thursday 06:00"
            and (duration == 432000 or (args.allow_short and 0 < duration < 432000))
        ):
            raise ValueError(
                f"Select the complete school assessment at one-second resolution in {path}."
            )
        if status.get("solver_sha256") != version:
            raise ValueError("Set --source-root to the THAPPS folder saved with this assessment.")
        for case in labels:
            run = path / case / "run"
            md = read_json(run / "run_summary.json")["metadata"]
            if not (
                md["case"] == case
                and md["scenario"] == "assessment"
                and md["complete"]
                and md["clock_start"] == status["clock_start"]
                and md["duration_s"] == duration
                and md["time_step_s"] == 1
                and md.get("solver_sha256") == version
            ):
                raise ValueError(f"Check the selected batch and source for {case}.")
            base = "s3" if case == "S7X" else case.lower()
            expected = dict(
                inp=f"inputs/{base}/network.inp",
                network_properties=f"inputs/{base}/network_properties_assessment.xlsx",
                physical_properties="inputs/physical_properties.xlsx",
                settings="config.py",
                runner="school_example_utilities/cases.py",
                workflow="assessment/run.py",
            )
            if case == "S7X":
                extra = md["exploratory_comparison"]
                if not (
                    extra["base"] == "S3"
                    and extra.get("corrected") is True
                    and extra.get("source_seconds") == 86400
                    and md.get("initial_temperature_basis") == "bulk_snapshot"
                    and extra["schedule"] == "S6X"
                    and extra["column"] == "P_CIRC"
                ):
                    raise ValueError(
                        "The selected supplementary case differs from the S7X comparison."
                    )
                expected["schedule_workbook"] = "inputs/s6x/network_properties_assessment.xlsx"
                expected["initial_temperature_file"] = "inputs/s7x/S7X_friday_0600_bulk.csv"
            for key, relative in expected.items():
                saved = md["input_files"][key]
                if (
                    saved["path"].replace("\\", "/") != relative
                    or sha256((school / relative).read_bytes()).hexdigest() != saved["sha256"]
                ):
                    raise ValueError(f"{case} used a different {relative}.")
            label = f"{case} · {duration} s test" if duration != 432000 else case
            sources.append((case, label, run, school / expected["inp"]))
    return sources


def school_heater_boundaries(case):
    """Count the heater train once and isolate the fresh bypass before the return junction."""
    bypass = "C0220" if case in ("S0", "S1") else "FTV2_TOP"
    return {
        "fresh": {"HWH_1__inlet": 1},
        "bypass": {bypass + "-C_CENTRAL_JOIN": 1},
        "outlet": {"HWH_3__outlet": 1},
        "distribution": {"TMV_CENTRAL-H0001": 1},
    }


def build_dashboards(args):
    """Keep generic case viewers separate from the two comparative paper maps."""
    from thapps.dashboard import Case, export_dashboard

    cases = _dashboard_sources(args)
    dest = args.output_dir.resolve() / "dashboards"
    if dest.exists():
        raise FileExistsError(f"Choose a new --output-dir. Keep the existing set in {dest}.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    block = 360 if args.block_reports is None else args.block_reports
    with TemporaryDirectory(dir=dest.parent) as staging:
        work = Path(staging) / "dashboards"
        for case, label, run, inp in cases:
            export_dashboard(
                Case(label, run, inp), work / (case + ".html"), block_reports=block,
                heater_boundaries=school_heater_boundaries(case),
            )
        work.rename(dest)
    print(f"Dashboard files saved in {dest}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=("design", "performance", "dashboards"))
    parser.add_argument(
        "--batch", type=Path, help="a fresh completed seven-case assessment result folder"
    )
    parser.add_argument("--output-dir", type=Path, default=MAPS / "results")
    parser.add_argument("--include-s7x", action="store_true", help="include the corrected S7X in the selected map or dashboard set")
    parser.add_argument(
        "--design-csv", action="store_true", help="also export the design comparison by section"
    )
    parser.add_argument("--source-root", type=Path, help="matching source saved with the batch")
    parser.add_argument("--allow-short", action="store_true", help="allow a short dashboard test")
    parser.add_argument("--block-reports", type=int, help="reports per dashboard block (default 360)")
    args = parser.parse_args()
    if args.design_csv and args.only in ("dashboards", "performance"):
        parser.error("Use --design-csv when building the design map.")
    if args.only == "dashboards":
        if args.batch is None:
            parser.error("Select a completed assessment folder with --batch.")
        return build_dashboards(args)
    if args.source_root or args.allow_short or args.block_reports is not None:
        parser.error("Use these options with --only dashboards.")
    if args.only != "design" and args.batch is None:
        parser.error("Supply --batch for the performance maps or select --only design.")
    models = {case: model(case) for case in LABELS}
    pages = {}
    if args.only != "performance":
        design = design_data(models, include_s7x=args.include_s7x)
        pages["Network_Design_Maps.html"] = build("design", design)
        if args.design_csv:
            pages["Design_sections.csv"] = design_sections_csv(design)
    if args.only != "design":
        settings = read_json(TEMPLATES / "presentation.json")
        directory = args.batch.resolve()
        payload, summaries = performance_data(
            models, directory, settings, include_s7x=args.include_s7x,
        )
        pages["Network_Performance_Maps.html"] = build(
            "performance",
            payload,
            performance_slots(payload, summaries, directory),
        )
    publish(args.output_dir, pages)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error)) from error
