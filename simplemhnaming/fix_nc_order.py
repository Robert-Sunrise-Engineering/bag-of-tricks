#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Renumber the off-network (NC) manholes in invert-in flow order.

``name_manholes.py`` orders components with no anchor by DFS post-order,
because a component with no sink has no flow direction to follow.  When the
manholes in such a component carry sensical invert-in elevations
(``INVERT1HIGHELEV`` in the ~5,000+ ft band, not the bogus ~50 ft values),
the invert gives the flow back: water runs from the high invert to the low
one, so the NC numbers should roll downhill too.

This script does everything ``name_manholes.py`` does — same graph, same
start manhole, identical names for every manhole connected to the anchors —
and only reorders the NC groups:

* a manhole with a sensible invert-in is ranked by that invert (high first);
* a manhole with a bogus/null invert inherits the mean of its sensible
  neighbours in the same component, when it has any;
* a manhole with no elevation information at all keeps its old DFS position
  (it is sorted after the elevated manholes, in DFS order).

Everything else — anchors, connected numbering, NC suffix, backup, dry-run
default — behaves exactly like the main script, which is left untouched.

Run with the ArcGIS Pro Python environment::

    "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\envs\\arcgispro-py3\\python.exe" ^
        fix_nc_order.py scratch.gdb\\SewerManholes ^
        --anchor-oids 56,57 --report nc_preview.csv --apply
"""

from __future__ import annotations

import math
import sys

import arcpy

import name_manholes as nm

# Invert-in values in this band are real surveyed elevations; anything below
# is one of the bogus (~50 ft) entries and is not used to infer flow.
SENSICAL_MIN = 1000.0


def sensible_invert(invert: dict[int, float | None], oid: int) -> float | None:
    """The manhole's invert-in when it is in the sensical band, else None."""
    value = invert.get(oid)
    if value is None or value < SENSICAL_MIN:
        return None
    return float(value)


def read_inverts(fc: str, field: str) -> dict[int, float | None]:
    """Read every feature's invert-in elevation by OID."""
    inverts: dict[int, float | None] = {}
    with arcpy.da.SearchCursor(fc, ["OID@", field]) as cursor:
        for oid, value in cursor:
            inverts[oid] = value
    return inverts


def effective_elevations(
    component: list[int],
    graph: dict[int, dict[int, float]],
    invert: dict[int, float | None],
) -> dict[int, tuple[float | None, str]]:
    """Map each manhole to ``(elevation, source)`` within one NC component.

    ``source`` is ``"invert"`` (its own sensible value), ``"neighbours"``
    (mean of sensible neighbours) or ``"none"`` (no information).
    """
    elev: dict[int, tuple[float | None, str]] = {}
    for oid in component:
        value = sensible_invert(invert, oid)
        elev[oid] = (value, "invert" if value is not None else "none")
    for oid, (value, source) in list(elev.items()):
        if source != "none":
            continue
        neighbours = [
            elev[n][0]
            for n in graph[oid]
            if n in elev and elev[n][0] is not None
        ]
        if neighbours:
            elev[oid] = (sum(neighbours) / len(neighbours), "neighbours")
    return elev


def nc_sequence(
    component: list[int],
    graph: dict[int, dict[int, float]],
    invert: dict[int, float | None],
) -> tuple[list[int], dict[int, tuple[float | None, str]]]:
    """Order one NC component upstream -> downstream: high invert first.

    Manholes without any elevation information keep the main script's DFS
    post-order relative to each other and sort after the elevated ones.
    """
    root = min(component, key=lambda oid: (-len(graph[oid]), oid))
    dfs = nm.dfs_postorder(graph, root, set(component))
    dfs_index = {oid: i for i, oid in enumerate(dfs)}
    elev = effective_elevations(component, graph, invert)

    def key(oid: int) -> tuple[int, float, int]:
        value, _source = elev[oid]
        if value is None:
            return (1, 0.0, dfs_index[oid])  # unknowns last, DFS order
        return (0, -value, dfs_index[oid])    # high invert first

    return sorted(component, key=key), elev


def reorder_nc(
    ordered: list[tuple[nm.Point, int]],
    distances: dict[int, float],
    graph: dict[int, dict[int, float]],
    invert: dict[int, float | None],
) -> tuple[list[tuple[nm.Point, int]], list[str]]:
    """Reorder the NC groups of ``ordered`` by invert; return notes."""
    groups: dict[int, list[nm.Point]] = {}
    for point, group in ordered:
        groups.setdefault(group, []).append(point)

    notes: list[str] = []
    rebuilt: list[tuple[nm.Point, int]] = []
    for group in sorted(groups):
        points = groups[group]
        if not all(math.isinf(distances[p.oid]) for p in points):
            rebuilt.extend((p, group) for p in points)
            continue
        component = [p.oid for p in points]
        sequence, elev = nc_sequence(component, graph, invert)
        by_oid = {p.oid: p for p in points}
        rebuilt.extend((by_oid[oid], group) for oid in sequence)

        steps = []
        for oid in sequence:
            value, source = elev[oid]
            shown = "n/a" if value is None else f"{value:.2f}"
            steps.append(f"OID {oid} ({shown}{' ' + source if source != 'invert' else ''})")
        notes.append(
            f"NC group {group}: " + " -> ".join(steps)
        )
    return rebuilt, notes


def main(argv: list[str] | None = None) -> int:
    args = nm.parse_args(argv)

    if not arcpy.Exists(args.feature_class):
        print(
            f"error: feature class not found: {args.feature_class}", file=sys.stderr
        )
        return 2

    field_names = {f.name.lower() for f in arcpy.ListFields(args.feature_class)}
    if args.field.lower() not in field_names:
        print(
            f"error: field {args.field!r} not found in {args.feature_class}",
            file=sys.stderr,
        )
        return 2

    sr_name, unit_name = nm.describe_units(args.feature_class)
    unit_label = unit_name or "units"
    points = nm.read_points(args.feature_class, args.field)
    invert = read_inverts(args.feature_class, "INVERT1HIGHELEV")

    known_oids = {p.oid for p in points}
    unknown = args.anchor_oid_set - known_oids
    if unknown:
        print(
            f"error: --anchor-oids not found in {args.feature_class}: "
            f"{sorted(unknown)}",
            file=sys.stderr,
        )
        return 2

    anchors = [p for p in points if p.oid in args.anchor_oid_set]
    assignable = [p for p in points if p.oid not in args.anchor_oid_set]

    mains_fc = args.mains or nm.find_companion_mains(args.feature_class)
    if not mains_fc:
        print(
            "error: no sewer-main feature class found; pass --mains "
            "<feature_class>",
            file=sys.stderr,
        )
        return 2
    if not arcpy.Exists(mains_fc):
        print(f"error: mains feature class not found: {mains_fc}", file=sys.stderr)
        return 2

    mains = nm.read_mains(mains_fc)
    mains_parts = [vertices for parts in mains for vertices in parts]

    graph = nm.build_main_graph(points, mains_parts, args.mains_tolerance)
    if not any(graph.values()):
        print(
            "error: no manholes were matched to the sewer mains; "
            "try a larger --mains-tolerance",
            file=sys.stderr,
        )
        return 2

    distances = nm.network_distances(graph, args.anchor_oid_set)
    candidates = [p for p in assignable if distances[p.oid] < float("inf")]
    if not candidates:
        print(
            "error: no manhole is connected to the anchor network",
            file=sys.stderr,
        )
        return 2
    start_point = max(candidates, key=lambda p: (distances[p.oid], -p.oid))
    start_oid = start_point.oid
    start_note = (
        f"start: OID {start_oid} (farthest from the sink, "
        f"{distances[start_oid]:.0f} {unit_label})"
    )

    # Same ordering as the main script, then NC groups re-ranked by invert.
    ordered = nm.order_network(
        points, args.anchor_oid_set, graph, start_oid, distances
    )
    ordered, nc_notes = reorder_nc(ordered, distances, graph, invert)

    assignments = nm.build_assignments(
        ordered, nm.existing_numbers(anchors)
    )
    for assignment in assignments:
        if math.isinf(distances[assignment.point.oid]):
            assignment.proposed += nm.NC_SUFFIX

    groups = {assignment.group for assignment in assignments}
    print(f"Feature class : {args.feature_class}")
    print(f"Field         : {args.field}")
    print(f"Spatial ref   : {sr_name}")
    print(f"Linear unit   : {unit_name}")
    print(
        f"Mains         : {mains_fc} "
        f"({len(mains)} features, tolerance {args.mains_tolerance:g} {unit_label})"
    )
    print(f"Start         : {start_note}")
    print(
        f"Points        : {len(points)} examined, {len(assignable)} to renumber, "
        f"{len(anchors)} anchors"
    )
    print(f"Groups        : {len(groups)}")
    print(f"Numbers in use: {sorted(nm.existing_numbers(anchors))}")

    print()
    print("NC groups ordered by invert-in (high -> low):")
    for note in nc_notes:
        print(f"  {note}")

    for index, (_group, last, nearest, gap) in enumerate(
        nm.roll_ends(assignments, anchors, graph)
    ):
        label = "Roll ends at  :" if index == 0 else "Branch ends at:"
        anchor_name = nearest.name if nearest.name is not None else "(unnamed)"
        print(
            f"{label} {last.proposed} (OID {last.point.oid}, "
            f"{gap:.0f} {unit_label} from {anchor_name})"
        )

    print()
    print("Numbering proposal (dry run)" if not args.apply else "Numbering proposal")
    header = (
        f"{'OID':>6}  {'Current':<12}  {'Proposed':<12}  "
        f"{'X':>16}  {'Y':>16}  {'Grp':>4}"
    )
    print(header)
    print("-" * len(header))
    for assignment in assignments:
        p = assignment.point
        current = "(null)" if p.name is None else str(p.name)
        print(
            f"{p.oid:>6}  {current:<12.12}  {assignment.proposed:<12}  "
            f"{p.x:>16.1f}  {p.y:>16.1f}  {assignment.group:>4}"
        )
    print("-" * len(header))

    nc_changes = [
        a for a in assignments
        if a.proposed != a.point.label
        and math.isinf(distances[a.point.oid])
    ]
    if nc_changes:
        print()
        print("NC renames:")
        for a in nc_changes:
            print(
                f"  OID {a.point.oid:>4}  {a.point.label} -> {a.proposed}  "
                f"(invert-in {sensible_invert(invert, a.point.oid)})"
            )

    print()
    print("Anchors (unchanged):")
    for p in sorted(anchors, key=lambda p: str(p.name)):
        print(f"  OID {p.oid:>4}  {p.name}")

    if args.report:
        try:
            nm.write_report(args.report, assignments, anchors)
        except OSError as exc:
            print(f"warning: could not write report: {exc}", file=sys.stderr)
    if args.html_path:
        try:
            nm.write_html(
                args.html_path,
                args.feature_class,
                args.field,
                (sr_name, unit_label),
                args.mains_tolerance,
                points,
                assignments,
                anchors,
                mains_parts,
                start_note,
            )
        except OSError as exc:
            print(f"warning: could not write HTML preview: {exc}", file=sys.stderr)

    written = 0
    skipped = 0
    if args.apply:
        print()
        if not args.no_backup:
            try:
                nm.backup_geodatabase(args.feature_class)
            except Exception as exc:  # noqa: BLE001 - nothing has been written
                print(
                    "error: backup failed, so no names were written. "
                    "Close anything using the geodatabase and try again.",
                    file=sys.stderr,
                )
                print(f"       {exc}", file=sys.stderr)
                return 2
        written, skipped = nm.apply_assignments(
            args.feature_class, args.field, assignments
        )
        print(f"Applied: {written} name(s) written, {skipped} unchanged or missing.")
    else:
        print()
        print("Dry run: no changes written. Re-run with --apply to write names.")

    print()
    print("Summary")
    print(f"  examined      : {len(points)}")
    print(f"  to renumber   : {len(assignable)}")
    print(f"  anchors       : {len(anchors)}")
    print(f"  assigned      : {written if args.apply else len(assignments)}")
    print(f"  skipped       : {skipped}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - last-resort clean exit
        sys.exit(nm.report_error(exc))
