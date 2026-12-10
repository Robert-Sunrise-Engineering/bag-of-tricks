#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Fill manhole FLOWDIR from the connected pipe network.

The rule, validated against the populated records:

* one pipe direction at the manhole -> that direction
* several pipes -> the compass direction of the single neighbour whose
  ``INVERT1HIGHELEV`` is lower (the downhill/outgoing pipe)
* no lower neighbour (sump), multiple downhill directions, or no pipes ->
  left blank and reported

Existing values are never overwritten.  Dry run by default; ``--apply``
copies the file geodatabase first, then fills only blanks in one edit
session.

Run with the ArcGIS Pro Python environment::

    "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\envs\\arcgispro-py3\\python.exe" ^
        populate_flowdir.py scratch.gdb\\SewerManholes --report flowdir_dry.csv

Exit codes:
    0  ran clean (no-pipe and sump are normal QA output)
    1  a conflict or ambiguous direction needs review
    2  error (bad inputs/CRS, backup failed, workspace lock, ...)
"""

from __future__ import annotations

import argparse
import collections
import csv
import math
import os
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime as _DateTime

import arcpy

DEFAULT_NAME_FIELD = "SSMHNAME"
DEFAULT_FLOWDIR_FIELD = "FLOWDIR"
DEFAULT_FROM_FIELD = "FROMMH"
DEFAULT_TO_FIELD = "TOMH"
DEFAULT_INVERT_FIELD = "INVERT1HIGHELEV"

DIRECTIONS = (
    "North",
    "Northeast",
    "East",
    "Southeast",
    "South",
    "Southwest",
    "West",
    "Northwest",
)

LOCK_HINTS = (
    "lock",
    "already in use",
    "in use",
    "being used",
    "cannot access",
    "failed to open",
)


# ---------------------------------------------------------------------------
# Geometry / value helpers
# ---------------------------------------------------------------------------


def is_blank(value: object) -> bool:
    if value is None:
        return True
    return not str(value).strip()


def number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def bearing(x1: float, y1: float, x2: float, y2: float) -> float:
    """Compass bearing in degrees, clockwise from north."""
    return math.degrees(math.atan2(x2 - x1, y2 - y1)) % 360.0


def compass(degrees: float) -> str:
    return DIRECTIONS[int((degrees + 22.5) // 45.0) % 8]


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class Manhole:
    oid: int
    name: str
    flowdir: object
    invert: float | None
    x: float
    y: float


@dataclass(frozen=True)
class Edge:
    neighbor: str
    direction: str
    main_oid: int


@dataclass
class FlowPlan:
    oid: int
    name: str
    existing: object
    candidate: str | None
    status: str  # write | matches | conflict | existing | unavailable
    note: str


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def field_info(fc: str) -> dict[str, object]:
    return {f.name.lower(): f for f in arcpy.ListFields(fc)}


def resolve_field(info: dict[str, object], name: str, fc: str, label: str) -> str:
    found = info.get(name.lower())
    if found is None:
        raise ValueError(f"field {name!r} ({label}) not found in {fc}")
    return found.name


def describe_units(fc: str) -> tuple[str, str]:
    desc = arcpy.Describe(fc)
    spatial_reference = desc.spatialReference
    if spatial_reference is None:
        return "Unknown", ""
    return (
        spatial_reference.name or "Unknown",
        spatial_reference.linearUnitName or "",
    )


def _gdb_root(path: str) -> str | None:
    head = os.path.abspath(path)
    while True:
        if head.lower().endswith(".gdb"):
            return head
        parent = os.path.dirname(head)
        if parent == head:
            return None
        head = parent


def find_companion_mains(fc: str) -> str | None:
    described = arcpy.Describe(fc)
    root = _gdb_root(described.path) or os.path.abspath(described.path)
    for wanted in ("SewerGravityMains", "SewerMains"):
        for dirpath, _dirnames, filenames in arcpy.da.Walk(
            root, datatype="FeatureClass"
        ):
            for name in filenames:
                if name.lower() == wanted.lower():
                    return os.path.join(dirpath, name)
    return None


def read_manholes(
    fc: str, name_field: str, flowdir_field: str, invert_field: str
) -> list[Manhole]:
    info = field_info(fc)
    fields = [
        "OID@",
        resolve_field(info, name_field, fc, "--name-field"),
        resolve_field(info, flowdir_field, fc, "--flowdir-field"),
        resolve_field(info, invert_field, fc, "--invert-field"),
        "SHAPE@",
    ]
    manholes = []
    skipped = 0
    with arcpy.da.SearchCursor(fc, fields) as cursor:
        for oid, name, flowdir, invert, shape in cursor:
            if shape is None:
                skipped += 1
                continue
            point = shape.firstPoint if hasattr(shape, "firstPoint") else shape[0]
            manholes.append(
                Manhole(
                    oid=oid,
                    name="" if name is None else str(name).strip(),
                    flowdir=flowdir,
                    invert=number(invert),
                    x=float(point.X),
                    y=float(point.Y),
                )
            )
    if skipped:
        print(f"warning: skipped {skipped} manhole(s) with null geometry.", file=sys.stderr)
    return manholes


def read_edges(
    mains_fc: str,
    from_field: str,
    to_field: str,
    manholes: list[Manhole],
) -> dict[str, list[Edge]]:
    """Return name -> connected-pipe edges with compass directions."""
    info = field_info(mains_fc)
    fields = [
        "OID@",
        resolve_field(info, from_field, mains_fc, "--from-field"),
        resolve_field(info, to_field, mains_fc, "--to-field"),
        "SHAPE@",
    ]
    xy = {m.name: (m.x, m.y) for m in manholes if m.name}
    edges: dict[str, list[Edge]] = collections.defaultdict(list)
    skipped = 0
    with arcpy.da.SearchCursor(mains_fc, fields) as cursor:
        for oid, from_name, to_name, shape in cursor:
            from_name = "" if from_name is None else str(from_name).strip()
            to_name = "" if to_name is None else str(to_name).strip()
            if not from_name or not to_name or from_name == to_name:
                skipped += 1
                continue
            if from_name not in xy or to_name not in xy or shape is None:
                skipped += 1
                continue
            start, end = shape.firstPoint, shape.lastPoint
            forward = compass(bearing(start.X, start.Y, end.X, end.Y))
            backward = compass(bearing(end.X, end.Y, start.X, start.Y))
            edges[from_name].append(Edge(to_name, forward, oid))
            edges[to_name].append(Edge(from_name, backward, oid))
    if skipped:
        print(
            f"warning: skipped {skipped} main(s) with a missing name or geometry.",
            file=sys.stderr,
        )
    return dict(edges)


# ---------------------------------------------------------------------------
# Planning (pure)
# ---------------------------------------------------------------------------


def derive_direction(
    manhole: Manhole,
    edges: list[Edge],
    unique_by_name: dict[str, Manhole],
) -> tuple[str | None, str]:
    """Return (direction, note) for one manhole."""
    if not edges:
        return None, "no connected pipe"

    directions = {edge.direction for edge in edges}
    if len(directions) == 1:
        return directions.pop(), "single pipe direction"

    if manhole.invert is None:
        return None, "no invert to compare"

    lower: list[Edge] = []
    unseen = 0
    for edge in edges:
        neighbor = unique_by_name.get(edge.neighbor)
        if neighbor is None or neighbor.invert is None:
            unseen += 1
            continue
        if neighbor.invert < manhole.invert:
            lower.append(edge)
    if not lower:
        if unseen:
            return None, "no lower neighbour with a usable invert"
        return None, "sump: no lower neighbour"

    lower_directions = {edge.direction for edge in lower}
    if len(lower_directions) == 1:
        return lower_directions.pop(), "single downhill direction"
    return None, "ambiguous: multiple downhill directions " + ", ".join(
        sorted(lower_directions)
    )


def plan_manhole(
    manhole: Manhole,
    edges: list[Edge],
    unique_by_name: dict[str, Manhole],
) -> FlowPlan:
    candidate, note = derive_direction(manhole, edges, unique_by_name)
    if is_blank(manhole.flowdir):
        if candidate is None:
            return FlowPlan(manhole.oid, manhole.name, manhole.flowdir, None,
                            "unavailable", note)
        return FlowPlan(manhole.oid, manhole.name, manhole.flowdir, candidate,
                        "write", note)
    # Existing value: leave it alone, but report agreement for QA.
    if candidate is None:
        return FlowPlan(manhole.oid, manhole.name, manhole.flowdir, None,
                        "existing", note)
    if str(manhole.flowdir).strip() == candidate:
        return FlowPlan(manhole.oid, manhole.name, manhole.flowdir, candidate,
                        "matches", note)
    return FlowPlan(
        manhole.oid,
        manhole.name,
        manhole.flowdir,
        candidate,
        "conflict",
        f"existing {manhole.flowdir!r}, rule gives {candidate!r}",
    )


def plan_all(
    manholes: list[Manhole], edges: dict[str, list[Edge]]
) -> tuple[list[FlowPlan], dict[str, list[Manhole]]]:
    by_name: dict[str, list[Manhole]] = collections.defaultdict(list)
    for manhole in manholes:
        if manhole.name:
            by_name[manhole.name].append(manhole)
    unique_by_name = {name: hits[0] for name, hits in by_name.items() if len(hits) == 1}

    plans = []
    for manhole in manholes:
        if manhole.name and len(by_name.get(manhole.name, [])) > 1:
            plans.append(
                FlowPlan(manhole.oid, manhole.name, manhole.flowdir, None,
                         "unavailable", "duplicate manhole name")
            )
            continue
        plans.append(plan_manhole(manhole, edges.get(manhole.name, []), unique_by_name))
    return plans, dict(by_name)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def backup_geodatabase(fc: str) -> str | None:
    described_path = arcpy.Describe(fc).path
    workspace = _gdb_root(described_path) or described_path
    if not os.path.isdir(workspace) or not workspace.lower().endswith(".gdb"):
        print(
            f"warning: could not identify a file geodatabase for backup "
            f"(workspace is {workspace!r}); no backup made.",
            file=sys.stderr,
        )
        return None
    stem = os.path.splitext(os.path.basename(workspace))[0]
    stamp = _DateTime.now().strftime("%Y%m%d_%H%M%S")
    destination = os.path.join(os.path.dirname(workspace), f"{stem}_backup_{stamp}.gdb")
    counter = 2
    while os.path.exists(destination):
        destination = os.path.join(
            os.path.dirname(workspace), f"{stem}_backup_{stamp}_{counter}.gdb"
        )
        counter += 1
    print(f"Backing up {workspace}")
    print(f"        -> {destination}")
    shutil.copytree(workspace, destination, ignore=shutil.ignore_patterns("*.lock"))
    return destination


def apply_writes(
    fc: str, flowdir_field: str, targets: dict[int, str]
) -> tuple[int, int]:
    workspace = _gdb_root(arcpy.Describe(fc).path) or arcpy.Describe(fc).path
    written = 0
    rows = 0
    editor = arcpy.da.Editor(workspace)
    editor.startEditing(False, False)
    operation_started = False
    saved = False
    try:
        editor.startOperation()
        operation_started = True
        with arcpy.da.UpdateCursor(fc, ["OID@", flowdir_field]) as cursor:
            for oid, value in cursor:
                if oid not in targets:
                    continue
                if is_blank(value):
                    cursor.updateRow([oid, targets[oid]])
                    written += 1
                    rows += 1
        editor.stopOperation()
        operation_started = False
        editor.stopEditing(True)
        saved = True
    finally:
        if operation_started:
            try:
                editor.stopOperation()
            except Exception:  # noqa: BLE001
                pass
        if not saved:
            try:
                editor.stopEditing(False)
            except Exception:  # noqa: BLE001
                pass
    return written, rows


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def text(value: object) -> str:
    return "" if is_blank(value) else str(value).strip()


def write_report(path: str, plans: list[FlowPlan]) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["OID", "SSMHNAME", "ExistingFlowDir", "ComputedFlowDir", "Status", "Note"]
        )
        for plan in plans:
            writer.writerow(
                [plan.oid, plan.name, text(plan.existing), plan.candidate or "",
                 plan.status, plan.note]
            )
    print(f"Wrote report: {path}")


def summarize(plans: list[FlowPlan]) -> tuple[dict[str, int], int]:
    counts = collections.Counter(plan.status for plan in plans)
    review = counts.get("conflict", 0) + sum(
        1 for plan in plans
        if plan.status == "unavailable" and plan.note.startswith("ambiguous")
    )
    return dict(counts), review


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Fill blank manhole FLOWDIR from connected pipe directions and "
            "downhill inverts. Existing values are never overwritten; dry "
            "run unless --apply."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("feature_class", help="Path to the manhole point feature class")
    parser.add_argument("--mains", metavar="FEATURE_CLASS",
                        help="Main line feature class; auto-detected if omitted")
    parser.add_argument("--name-field", default=DEFAULT_NAME_FIELD)
    parser.add_argument("--flowdir-field", default=DEFAULT_FLOWDIR_FIELD)
    parser.add_argument("--from-field", default=DEFAULT_FROM_FIELD)
    parser.add_argument("--to-field", default=DEFAULT_TO_FIELD)
    parser.add_argument("--invert-field", default=DEFAULT_INVERT_FIELD)
    parser.add_argument("--report", metavar="CSV", help="Write the per-manhole report")
    parser.add_argument("--apply", action="store_true",
                        help="Write the blanks (default is a dry run)")
    parser.add_argument("--no-backup", action="store_true",
                        help="Skip the automatic geodatabase backup when applying")
    return parser.parse_args(argv)


def report_error(exc: BaseException) -> int:
    message = str(exc)
    print(f"error: {message}", file=sys.stderr)
    if any(hint in message.lower() for hint in LOCK_HINTS):
        print(
            "The workspace appears to be locked. Close ArcGIS Pro (or any "
            "other application using this geodatabase) and try again.",
            file=sys.stderr,
        )
    return 2


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if not arcpy.Exists(args.feature_class):
        print(f"error: feature class not found: {args.feature_class}", file=sys.stderr)
        return 2

    mains_fc = args.mains or find_companion_mains(args.feature_class)
    if not mains_fc:
        print("error: no sewer-main feature class found; pass --mains <fc>",
              file=sys.stderr)
        return 2
    if not arcpy.Exists(mains_fc):
        print(f"error: mains feature class not found: {mains_fc}", file=sys.stderr)
        return 2

    try:
        manholes = read_manholes(
            args.feature_class, args.name_field, args.flowdir_field, args.invert_field
        )
        edges = read_edges(mains_fc, args.from_field, args.to_field, manholes)
        plans, by_name = plan_all(manholes, edges)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    units = describe_units(args.feature_class)
    if units[1] and "degree" in units[1].lower():
        print(
            f"warning: linear unit is {units[1]!r}; compass bearings assume a "
            "projected coordinate system.",
            file=sys.stderr,
        )

    for name, hits in by_name.items():
        if len(hits) > 1:
            print(f"warning: name {name!r} appears on more than one manhole.",
                  file=sys.stderr)

    targets = {
        plan.oid: plan.candidate
        for plan in plans
        if plan.status == "write" and plan.candidate
    }
    counts, review = summarize(plans)

    print("Flow direction")
    print(f"  manholes : {len(manholes)}")
    print(f"  write    : {len(targets)}")
    print(f"  existing : {counts.get('existing', 0)}")
    print(f"  matches  : {counts.get('matches', 0)}")
    print(f"  conflict : {counts.get('conflict', 0)}")
    print(f"  blank/no rule : {counts.get('unavailable', 0)}")
    for plan in plans:
        if plan.status == "conflict":
            print(f"    CONFLICT {plan.name}: {plan.note}")
    for plan in plans:
        if plan.status == "unavailable" and plan.note.startswith("ambiguous"):
            print(f"    AMBIGUOUS {plan.name}: {plan.note}")
    if review:
        print(f"  review   : {review} row(s) need a human decision")

    if args.report:
        try:
            write_report(args.report, plans)
        except OSError as exc:
            print(f"warning: could not write report: {exc}", file=sys.stderr)

    if args.apply:
        print()
        if not args.no_backup:
            try:
                destination = backup_geodatabase(args.feature_class)
            except Exception as exc:  # noqa: BLE001 - nothing written yet
                print(
                    "error: backup failed, so no fields were written. "
                    "Close anything using the geodatabase and try again.",
                    file=sys.stderr,
                )
                print(f"       {exc}", file=sys.stderr)
                return 2
            if destination is None:
                print(
                    "error: could not create a geodatabase backup, so no "
                    "fields were written. Re-run with --no-backup to skip it.",
                    file=sys.stderr,
                )
                return 2
        written, rows = apply_writes(
            args.feature_class,
            resolve_field(field_info(args.feature_class), args.flowdir_field,
                          args.feature_class, "--flowdir-field"),
            targets,
        )
        print(f"Applied: {written} field(s) written across {rows} manhole(s).")
    else:
        print()
        print(f"Dry run: no changes written. {len(targets)} blank(s) would be filled.")
        print("Re-run with --apply to write them.")

    return 1 if review else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - last-resort clean exit
        sys.exit(report_error(exc))
