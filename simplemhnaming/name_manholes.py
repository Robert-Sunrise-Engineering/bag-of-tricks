#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Fill NULL / blank manhole names with a spatial MH-### convention.

The numbering order is reading-English: bands of points run north to south,
and within each band points are numbered west to east.  Bands are anchored on
the northernmost unnumbered manhole ("seed band" rows), so the first name
always belongs to the northernmost point and the rows need no fixed latitude
grid.

Run with a normal (dry-run) preview first::

    "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\envs\\arcgispro-py3\\python.exe" ^
        name_manholes.py scratch.gdb\\SewerManholes --row-height 200 ^
        --report preview.csv --html preview.html

Add ``--apply`` to write the proposed names.  By default the file
geodatabase is backed up beside itself before any write.

No ArcGIS Pro toolbox or third-party package is required; only ``arcpy``.
"""

from __future__ import annotations

import argparse
import csv
import heapq
import math
import os
import re
import shutil
import sys
from dataclasses import dataclass
# Alias: arcpy's bootstrap rebinds the bare name ``datetime`` in ``__main__``
# to the datetime *module*, so a plain ``from datetime import datetime`` is
# unreliable when this file is run as a script.
from datetime import datetime as _DateTime
from html import escape

import arcpy

DEFAULT_FIELD = "SSMHNAME"
DEFAULT_ROW_HEIGHT = 200.0
DEFAULT_PREFIX = "MH-"
DEFAULT_DIGITS = 3

LOCK_HINTS = (
    "lock",
    "already in use",
    "in use",
    "being used",
    "cannot access",
    "failed to open",
)


@dataclass
class Point:
    """One manhole, as read from the feature class."""

    oid: int
    name: object  # None or str
    x: float
    y: float


@dataclass
class Assignment:
    """A proposed name for one point."""

    point: Point
    proposed: str
    row: int


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------


def is_missing(value) -> bool:
    """True when a name is NULL or whitespace-only."""
    return value is None or str(value).strip() == ""


def order_missing(points: list[Point], row_height: float) -> list[tuple[Point, int]]:
    """Order missing points into north-to-south rows, west-to-east within a row.

    ``points`` must all be missing.  Returns ``(point, row_number)`` pairs in
    final numbering order, with ``row_number`` starting at 1.
    """
    remaining = sorted(points, key=lambda p: (-p.y, p.x, p.oid))
    ordered: list[tuple[Point, int]] = []
    row_number = 1
    while remaining:
        seed = remaining[0]  # northernmost point still unnumbered
        band = [p for p in remaining if seed.y - p.y <= row_height]
        band.sort(key=lambda p: (p.x, p.oid))  # west -> east
        ordered.extend((p, row_number) for p in band)
        remaining = remaining[len(band):]  # band is a Y-sorted prefix
        row_number += 1
    return ordered


def order_east(points: list[Point]) -> list[tuple[Point, int]]:
    """Order points by walking from each seed to its nearest eastern neighbour.

    The northernmost point starts the first pass.  From there the next point is
    the closest unvisited manhole strictly to the east (greater X).  When no
    eastern manhole remains, the pass ends and the next pass starts at the
    northernmost unvisited point.  Returns ``(point, pass_number)`` pairs.
    """
    remaining = sorted(points, key=lambda p: (-p.y, p.x, p.oid))
    ordered: list[tuple[Point, int]] = []
    pass_number = 1
    while remaining:
        current = remaining.pop(0)  # northernmost point of this pass
        ordered.append((current, pass_number))
        while True:
            east = [p for p in remaining if p.x > current.x]
            if not east:
                break
            # Squared distance is enough for comparison.
            nxt = min(
                east,
                key=lambda p: (
                    (p.x - current.x) ** 2 + (p.y - current.y) ** 2,
                    p.x,
                    p.y,
                    p.oid,
                ),
            )
            remaining.remove(nxt)
            ordered.append((nxt, pass_number))
            current = nxt
        pass_number += 1
    return ordered


# ---------------------------------------------------------------------------
# Sewer-main network ordering
# ---------------------------------------------------------------------------


def read_mains(fc: str) -> list[tuple[int, list[list[tuple[float, float]]]]]:
    """Read polylines as ``(main_oid, [part_vertices, ...])``."""
    mains = []
    with arcpy.da.SearchCursor(fc, ["OID@", "SHAPE@"]) as cursor:
        for oid, geom in cursor:
            if geom is None:
                continue
            parts = []
            for part in geom:
                vertices = [(p.X, p.Y) for p in part]
                if len(vertices) >= 2:
                    parts.append(vertices)
            if parts:
                mains.append((oid, parts))
    return mains


def find_companion_mains(fc: str) -> str | None:
    """Look for a conventional gravity-mains feature class beside ``fc``."""
    workspace = arcpy.Describe(fc).path
    previous = arcpy.env.workspace
    try:
        arcpy.env.workspace = workspace
        names = arcpy.ListFeatureClasses() or []
    finally:
        arcpy.env.workspace = previous
    for wanted in ("SewerGravityMains", "SewerMains"):
        for name in names:
            if name.lower() == wanted.lower():
                return os.path.join(workspace, name)
    return None


def project_on_line(
    px: float, py: float, vertices: list[tuple[float, float]]
) -> tuple[float, float]:
    """Return ``(distance, distance_along)`` from a point to a polyline."""
    best = None
    along = 0.0
    for (x1, y1), (x2, y2) in zip(vertices, vertices[1:]):
        dx, dy = x2 - x1, y2 - y1
        segment_sq = dx * dx + dy * dy
        if segment_sq == 0:
            t = 0.0
        else:
            t = ((px - x1) * dx + (py - y1) * dy) / segment_sq
            t = max(0.0, min(1.0, t))
        qx, qy = x1 + t * dx, y1 + t * dy
        distance = math.hypot(px - qx, py - qy)
        measure = along + t * math.sqrt(segment_sq)
        if best is None or distance < best[0]:
            best = (distance, measure)
        along += math.sqrt(segment_sq)
    return best if best is not None else (float("inf"), 0.0)


def build_main_graph(
    points: list[Point],
    mains: list[tuple[int, list[list[tuple[float, float]]]]],
    tolerance: float,
) -> dict[int, dict[int, float]]:
    """Connect manholes that are consecutive along the same main.

    Returns an adjacency map ``oid -> {neighbour_oid: distance_along_main}``.
    """
    graph: dict[int, dict[int, float]] = {p.oid: {} for p in points}
    for _main_oid, parts in mains:
        for vertices in parts:
            hits = []
            for p in points:
                distance, measure = project_on_line(p.x, p.y, vertices)
                if distance <= tolerance:
                    hits.append((measure, p.oid))
            hits.sort()
            for (measure_a, a), (measure_b, b) in zip(hits, hits[1:]):
                if a == b:
                    continue
                weight = abs(measure_b - measure_a)
                if b not in graph[a] or weight < graph[a][b]:
                    graph[a][b] = weight
                    graph[b][a] = weight
    return graph


def connected_components(graph: dict[int, dict[int, float]]) -> list[list[int]]:
    seen: set[int] = set()
    components: list[list[int]] = []
    for start in sorted(graph):
        if start in seen:
            continue
        seen.add(start)
        stack = [start]
        component = []
        while stack:
            node = stack.pop()
            component.append(node)
            for neighbour in graph[node]:
                if neighbour not in seen:
                    seen.add(neighbour)
                    stack.append(neighbour)
        components.append(sorted(component))
    return components


def network_distances(
    graph: dict[int, dict[int, float]], sources: set[int]
) -> dict[int, float]:
    """Shortest network distance from any source node to every node."""
    infinity = float("inf")
    distance = {oid: infinity for oid in graph}
    queue = []
    for source in sources:
        if source in graph:
            distance[source] = 0.0
            heapq.heappush(queue, (0.0, source))
    while queue:
        d, node = heapq.heappop(queue)
        if d > distance[node]:
            continue
        for neighbour, weight in graph[node].items():
            candidate = d + weight
            if candidate < distance[neighbour] - 1e-9:
                distance[neighbour] = candidate
                heapq.heappush(queue, (candidate, neighbour))
    return distance


def dfs_postorder(
    graph: dict[int, dict[int, float]], start: int, allowed: set[int]
) -> list[int]:
    """Depth-first post-order: children before parents, root last."""
    order: list[int] = []
    visited = {start}
    stack = [(start, iter(sorted(graph[start])))]
    while stack:
        node, neighbours = stack[-1]
        advanced = False
        for neighbour in neighbours:
            if neighbour in allowed and neighbour not in visited:
                visited.add(neighbour)
                stack.append((neighbour, iter(sorted(graph[neighbour]))))
                advanced = True
                break
        if not advanced:
            stack.pop()
            order.append(node)
    return order


def dfs_postorder_from(
    graph: dict[int, dict[int, float]],
    root: int,
    allowed: set[int],
    first: int,
) -> list[int]:
    """Post-order that walks the root-to-``first`` path first.

    Because ``first`` is reached before any side branch, a leaf ``first`` is
    emitted as the very first node while the traversal still ends at ``root``.
    """
    parent = {root: None}
    stack = [root]
    while stack:
        node = stack.pop()
        if node == first:
            break
        for neighbour in graph[node]:
            if neighbour not in parent:
                parent[neighbour] = node
                stack.append(neighbour)

    next_on_path: dict[int, int] = {}
    if first in parent:
        path = []
        node = first
        while node is not None:
            path.append(node)
            node = parent.get(node)
        path.reverse()
        next_on_path = {
            path[i]: path[i + 1] for i in range(len(path) - 1)
        }

    def ordered_children(node: int) -> list[int]:
        children = sorted(graph[node])
        if node in next_on_path:
            path_child = next_on_path[node]
            children = [path_child] + [c for c in children if c != path_child]
        return children

    order: list[int] = []
    visited = {root}
    stack = [[root, ordered_children(root), 0]]
    while stack:
        node, children, index = stack[-1]
        advanced = False
        while index < len(children):
            neighbour = children[index]
            index += 1
            if neighbour in allowed and neighbour not in visited:
                visited.add(neighbour)
                stack[-1][2] = index
                stack.append([neighbour, ordered_children(neighbour), 0])
                advanced = True
                break
        if not advanced:
            stack[-1][2] = index
            stack.pop()
            order.append(node)
    return order


def order_network(
    points: list[Point],
    named_oids: set[int],
    graph: dict[int, dict[int, float]],
    start_oid: int | None = None,
    disconnected_last: bool = False,
) -> list[tuple[Point, int]]:
    """Roll numbers along the mains so the highest numbers end at the named ones.

    Each connected component is traversed depth-first in post-order, so a
    component is numbered from its outer branches inward and its traversal
    root is last.  Components that do not contain an existing name are
    numbered first; the component(s) holding the existing names come last and
    therefore receive the highest numbers.

    When ``start_oid`` is given, the component holding it is numbered first
    with that manhole as its first stop.  By default the opening contiguous run
    is kept together, the off-network components follow, and the rest of the
    network then rolls on to the existing names.  With ``disconnected_last``
    the whole connected network is numbered first and the off-network
    components are placed at the very end (pair this with ``--nc-suffix``).
    """
    by_oid = {p.oid: p for p in points}
    components = connected_components(graph)

    def has_named(component: list[int]) -> bool:
        return any(oid in named_oids for oid in component)

    def root_of(component: list[int]) -> int:
        candidates = (
            [oid for oid in component if oid in named_oids]
            if has_named(component)
            else component
        )
        return min(candidates, key=lambda oid: (-len(graph[oid]), oid))

    def sequence(component: list[int], first_oid: int | None = None) -> list[int]:
        allowed = set(component)
        root = root_of(component)
        if first_oid is None:
            ordered = dfs_postorder(graph, root, allowed)
        else:
            ordered = dfs_postorder_from(graph, root, allowed, first_oid)
            if not ordered or ordered[0] != first_oid:
                ordered = [first_oid] + [o for o in ordered if o != first_oid]
        return [oid for oid in ordered if oid not in named_oids]

    outer = [c for c in components if not has_named(c)]
    rooted = [c for c in components if has_named(c)]
    outer.sort(key=lambda c: min(c))
    rooted.sort(key=lambda c: -len(c))

    groups: list[tuple[list[int], int]] = []
    if disconnected_last:
        if start_oid is None:
            for index, component in enumerate(rooted + outer):
                groups.append((sequence(component), index + 1))
        else:
            start_component = next(c for c in components if start_oid in c)
            if not has_named(start_component):
                raise ValueError(
                    "--start-oid must be on the connected main network when "
                    "--disconnected-last is used"
                )
            groups.append((sequence(start_component, first_oid=start_oid), 1))
            group = 2
            remaining = [c for c in rooted if c is not start_component] + outer
            for component in remaining:
                groups.append((sequence(component), group))
                group += 1
    elif start_oid is None:
        for index, component in enumerate(outer + rooted):
            groups.append((sequence(component), index + 1))
    else:
        start_component = next(c for c in components if start_oid in c)
        other_outer = [c for c in outer if c is not start_component]
        other_rooted = [c for c in rooted if c is not start_component]
        other = other_outer + other_rooted

        if has_named(start_component):
            start_sequence = sequence(start_component, first_oid=start_oid)
            # Keep the opening network run together.
            prefix: list[int] = []
            for index, oid in enumerate(start_sequence):
                if index == 0 or oid in graph[start_sequence[index - 1]]:
                    prefix.append(oid)
                else:
                    break
            rest = start_sequence[len(prefix):]
            groups.append((prefix, 1))
            group = 2
            for component in other:
                groups.append((sequence(component), group))
                group += 1
            groups.append((rest, group))
        else:
            groups.append((sequence(start_component, first_oid=start_oid), 1))
            group = 2
            for component in other:
                groups.append((sequence(component), group))
                group += 1

    ordered: list[tuple[Point, int]] = []
    for group_sequence, group in groups:
        ordered.extend((by_oid[oid], group) for oid in group_sequence)
    return ordered


def existing_numbers(points: list[Point], prefix: str) -> set[int]:
    """Integers already used by names matching ``<prefix><digits>``."""
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    used: set[int] = set()
    for p in points:
        if is_missing(p.name):
            continue
        match = pattern.match(str(p.name).strip())
        if match:
            used.add(int(match.group(1)))
    return used


def build_assignments(
    ordered: list[tuple[Point, int]],
    used: set[int],
    prefix: str,
    digits: int,
) -> list[Assignment]:
    """Assign the next unused integers, skipping numbers already in use."""
    used = set(used)  # do not mutate the caller's set
    assignments: list[Assignment] = []
    number = 1
    for point, row in ordered:
        while number in used:
            number += 1
        # A number wider than the padding width simply widens the name.
        name = prefix + format(number, f"0{digits}d")
        assignments.append(Assignment(point=point, proposed=name, row=row))
        used.add(number)
        number += 1
    return assignments


# ---------------------------------------------------------------------------
# Reading / writing the feature class
# ---------------------------------------------------------------------------


def describe_units(fc: str) -> tuple[str, str]:
    """Return (spatial reference name, linear unit name) for the feature class."""
    desc = arcpy.Describe(fc)
    sr = desc.spatialReference
    return sr.name, sr.linearUnitName


def read_points(fc: str, field: str) -> list[Point]:
    """Read every feature's OID, current name and XY position."""
    points: list[Point] = []
    with arcpy.da.SearchCursor(fc, ["OID@", field, "SHAPE@XY"]) as cursor:
        for oid, name, xy in cursor:
            x, y = xy
            points.append(Point(oid=oid, name=name, x=float(x), y=float(y)))
    return points


def backup_geodatabase(fc: str) -> str | None:
    """Copy the containing file geodatabase beside itself; return the copy path."""
    workspace = arcpy.Describe(fc).path
    if not os.path.isdir(workspace) or not workspace.lower().endswith(".gdb"):
        print(
            f"warning: could not identify a file geodatabase for backup "
            f"(workspace is {workspace!r}); no backup made.",
            file=sys.stderr,
        )
        return None
    stem = os.path.splitext(os.path.basename(workspace))[0]
    stamp = _DateTime.now().strftime("%Y%m%d_%H%M%S")
    destination = os.path.join(
        os.path.dirname(workspace), f"{stem}_backup_{stamp}.gdb"
    )
    print(f"Backing up {workspace}")
    print(f"        -> {destination}")
    # Stale .sr.lock files are transient workspace state, not data.
    shutil.copytree(
        workspace, destination, ignore=shutil.ignore_patterns("*.sr.lock")
    )
    return destination


def apply_assignments(
    fc: str,
    field: str,
    assignments: list[Assignment],
    force: bool = False,
) -> tuple[int, int]:
    """Write proposed names.

    By default only rows whose current value is missing are written, so a
    re-run cannot duplicate names or overwrite work done in the meantime.  With
    ``force`` every assigned row is written (used by ``--renumber``).

    This feature class must be updated inside an edit session, so one is
    opened around the cursor.  Edits are saved only when the whole update
    completes without error.
    """
    proposed_by_oid = {a.point.oid: a.proposed for a in assignments}
    workspace = arcpy.Describe(fc).path
    written = 0
    skipped = 0

    editor = arcpy.da.Editor(workspace)
    editor.startEditing(False, False)  # (with_undo=False, multiuser_mode=False)
    operation_started = False
    saved = False
    try:
        editor.startOperation()
        operation_started = True
        with arcpy.da.UpdateCursor(fc, ["OID@", field]) as cursor:
            for row in cursor:
                oid, current = row
                if oid not in proposed_by_oid:
                    continue
                if force or is_missing(current):
                    row[1] = proposed_by_oid[oid]
                    cursor.updateRow(row)
                    written += 1
                elif current != proposed_by_oid[oid]:
                    skipped += 1
        editor.stopOperation()
        operation_started = False
        editor.stopEditing(True)  # save
        saved = True
    finally:
        if operation_started:
            try:
                editor.stopOperation()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
        if not saved:
            try:
                editor.stopEditing(False)  # discard on failure
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
    return written, skipped


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def write_report(
    path: str,
    assignments: list[Assignment],
    already_named: list[Point],
) -> None:
    """Write the full OID -> name mapping (missing first, then existing)."""
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["OID", "CurrentName", "ProposedName", "WillChange", "X", "Y", "Row"]
        )
        for assignment in assignments:
            p = assignment.point
            writer.writerow(
                [
                    p.oid,
                    "" if p.name is None else p.name,
                    assignment.proposed,
                    "yes",
                    f"{p.x:.3f}",
                    f"{p.y:.3f}",
                    assignment.row,
                ]
            )
        for p in sorted(already_named, key=lambda p: str(p.name)):
            writer.writerow(
                [p.oid, p.name, p.name, "no", f"{p.x:.3f}", f"{p.y:.3f}", ""]
            )
    print(f"Wrote report: {path}")


def write_html(
    path: str,
    fc: str,
    field: str,
    row_height: float,
    units: tuple[str, str],
    points: list[Point],
    assignments: list[Assignment],
    already_named: list[Point],
    layout_note: str = "",
    show_bands: bool = True,
    mains_parts: list[list[tuple[float, float]]] | None = None,
) -> None:
    """Write a small labeled SVG scatter so numbering can be eyeballed."""
    if not points:
        print("warning: no points to draw; skipping HTML preview.", file=sys.stderr)
        return

    xs = [p.x for p in points]
    ys = [p.y for p in points]
    if mains_parts:
        for vertices in mains_parts:
            xs.extend(v[0] for v in vertices)
            ys.extend(v[1] for v in vertices)
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(max_x - min_x, 1.0)
    span_y = max(max_y - min_y, 1.0)

    margin = 70.0
    target_w, target_h = 1000.0, 1200.0
    scale = min(
        (target_w - 2 * margin) / span_x,
        (target_h - 2 * margin) / span_y,
    )
    width = span_x * scale + 2 * margin
    height = span_y * scale + 2 * margin

    def sx(x: float) -> float:
        return margin + (x - min_x) * scale

    def sy(y: float) -> float:
        return margin + (max_y - y) * scale

    parts: list[str] = []
    parts.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width:.1f} '
        f'{height:.1f}" width="100%" style="max-width:{width:.0f}px;height:auto">'
    )
    parts.append(
        f'<rect x="0" y="0" width="{width:.1f}" height="{height:.1f}" fill="#ffffff"/>'
    )

    if mains_parts:
        for vertices in mains_parts:
            commands = " ".join(
                f"{'M' if i == 0 else 'L'}{sx(x):.1f},{sy(y):.1f}"
                for i, (x, y) in enumerate(vertices)
            )
            parts.append(
                f'<path d="{commands}" fill="none" stroke="#aebbc8" '
                f'stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>'
            )

    # Alternating bands show how the rows were cut.
    rows: dict[int, list[Point]] = {}
    for assignment in assignments:
        rows.setdefault(assignment.row, []).append(assignment.point)
    if show_bands:
        for row_number in sorted(rows):
            band_points = rows[row_number]
            top = max(p.y for p in band_points)
            bottom = min(p.y for p in band_points)
            y_top = sy(top)
            band_height = max(sy(bottom) - y_top, 1.0)
            fill = "#eef4fa" if row_number % 2 else "#f8fbfe"
            parts.append(
                f'<rect x="{margin - 20:.1f}" y="{y_top:.1f}" '
                f'width="{width - 2 * margin + 40:.1f}" height="{band_height:.1f}" '
                f'fill="{fill}"/>'
            )
            parts.append(
                f'<text x="{margin - 26:.1f}" y="{y_top + 11:.1f}" '
                f'font-family="Segoe UI, sans-serif" font-size="10" '
                f'fill="#8a97a5" text-anchor="end">row {row_number}</text>'
            )

    for assignment in assignments:
        p = assignment.point
        cx, cy = sx(p.x), sy(p.y)
        parts.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3.4" fill="#1f6fb2" '
            f'stroke="#ffffff" stroke-width="0.8">'
            f'<title>OID {p.oid}: {escape(assignment.proposed)} '
            f'({p.x:.1f}, {p.y:.1f}) row {assignment.row}</title></circle>'
        )
        parts.append(
            f'<text x="{cx + 5:.1f}" y="{cy - 3:.1f}" '
            f'font-family="Segoe UI, sans-serif" font-size="9.5" fill="#1a3b57">'
            f'{escape(assignment.proposed)}</text>'
        )

    for p in already_named:
        cx, cy = sx(p.x), sy(p.y)
        parts.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="4.6" fill="#d97706" '
            f'stroke="#ffffff" stroke-width="1">'
            f'<title>OID {p.oid}: {escape(str(p.name))} '
            f'({p.x:.1f}, {p.y:.1f}) already named</title></circle>'
        )
        parts.append(
            f'<text x="{cx + 7:.1f}" y="{cy - 4:.1f}" '
            f'font-family="Segoe UI, sans-serif" font-size="10.5" '
            f'font-weight="600" fill="#8a4b00">{escape(str(p.name))}</text>'
        )

    parts.append("</svg>")

    sr_name, unit_name = units
    already_count = len(already_named)
    missing_count = len(assignments)
    row_count = len(rows)
    mains_legend = (
        '<li><span style="display:inline-block;width:16px;height:2px;'
        'background:#aebbc8;margin-right:6px;vertical-align:3px"></span>'
        "sewer main</li>"
        if mains_parts
        else ""
    )

    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Manhole naming preview</title>
<style>
  body {{ font-family: "Segoe UI", sans-serif; margin: 24px; color: #1d2733;
         background: #ffffff; }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  .meta {{ margin: 0 0 14px; color: #52606d; font-size: 13px; }}
  .legend {{ list-style: none; display: flex; gap: 22px; padding: 0;
             margin: 0 0 14px; font-size: 13px; }}
  .swatch {{ display: inline-block; width: 11px; height: 11px;
             border-radius: 50%; margin-right: 6px; vertical-align: -1px; }}
  .grid {{ border: 1px solid #dde3ea; border-radius: 6px; overflow: hidden; }}
  table {{ border-collapse: collapse; margin-top: 18px; font-size: 13px; }}
  td {{ padding: 3px 14px 3px 0; }}
  td.label {{ color: #52606d; }}
  code {{ background: #f1f4f7; padding: 1px 5px; border-radius: 4px; }}
</style>
</head>
<body>
<h1>Manhole naming preview</h1>
<p class="meta"><code>{escape(fc)}</code> &middot; field <code>{escape(field)}</code>
&middot; {escape(layout_note) if layout_note else f"rows anchored every {row_height:g} {escape(unit_name or 'units')}"}
&middot; {escape(sr_name)}</p>
<ul class="legend">
  <li><span class="swatch" style="background:#1f6fb2"></span>proposed name ({missing_count})</li>
  <li><span class="swatch" style="background:#d97706;width:13px;height:13px"></span>already named, unchanged ({already_count})</li>
  {mains_legend}
</ul>
<div class="grid">
{chr(10).join(parts)}
</div>
<table>
  <tr><td class="label">Examined</td><td>{len(points)}</td></tr>
  <tr><td class="label">Proposed</td><td>{missing_count}</td></tr>
  <tr><td class="label">Already named</td><td>{already_count}</td></tr>
  <tr><td class="label">Groups</td><td>{row_count}</td></tr>
</table>
</body>
</html>
"""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(document)
    print(f"Wrote HTML preview: {path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Fill NULL/blank manhole names with a spatial reading-order "
            "convention (north to south rows, west to east within a row)."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("feature_class", help="Path to the manhole point feature class")
    parser.add_argument(
        "--field", default=DEFAULT_FIELD, help="Manhole-name field to fill"
    )
    parser.add_argument(
        "--row-height",
        type=float,
        default=DEFAULT_ROW_HEIGHT,
        help="Vertical band height, in the feature class linear unit",
    )
    parser.add_argument(
        "--prefix", default=DEFAULT_PREFIX, help="Name prefix before the number"
    )
    parser.add_argument(
        "--digits",
        type=int,
        default=DEFAULT_DIGITS,
        help="Zero-pad width; numbers wider than this simply widen",
    )
    parser.add_argument(
        "--report", metavar="CSV", help="Write the full OID -> name mapping to CSV"
    )
    parser.add_argument(
        "--html", dest="html_path", metavar="HTML",
        help="Write a labeled SVG scatter preview to HTML",
    )
    parser.add_argument(
        "--order",
        choices=("rows", "east", "network"),
        default="rows",
        help=(
            "rows: north-to-south bands, west-to-east inside a band. "
            "east: each pass starts at the northernmost remaining manhole "
            "and steps to its nearest unvisited manhole to the east. "
            "network: follow the sewer mains, ending at the existing names"
        ),
    )
    parser.add_argument(
        "--mains",
        metavar="FEATURE_CLASS",
        help=(
            "Sewer-main line feature class for --order network and the HTML "
            "overlay; auto-detected as SewerGravityMains/SewerMains if omitted"
        ),
    )
    parser.add_argument(
        "--mains-tolerance",
        type=float,
        default=10.0,
        help="Distance within which a manhole is considered on a main",
    )
    parser.add_argument(
        "--start-oid",
        type=str,
        default=None,
        help=(
            "With --order network, make this manhole OID the first numbered "
            "manhole (MH-001), or use 'farthest' for the manhole with the "
            "greatest network distance from the existing names (the sink)"
        ),
    )
    parser.add_argument(
        "--disconnected-last",
        action="store_true",
        help=(
            "With --order network, number the connected network first and put "
            "the off-network components at the end"
        ),
    )
    parser.add_argument(
        "--nc-suffix",
        default="",
        metavar="SUFFIX",
        help=(
            "Suffix appended to names on off-network components (for example "
            "NC gives MH-099NC); implies nothing about their order"
        ),
    )
    parser.add_argument(
        "--renumber",
        action="store_true",
        help=(
            "Recompute names for every manhole except --anchor-oids. "
            "Existing names are overwritten, so an automatic backup is made"
        ),
    )
    parser.add_argument(
        "--anchor-oids",
        default="",
        metavar="OID[,OID...]",
        help="Comma-separated OIDs kept unchanged by --renumber (e.g. 56,57)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the proposed names (default is a dry run)",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip the automatic geodatabase backup when applying",
    )
    args = parser.parse_args(argv)
    if args.row_height <= 0:
        parser.error("--row-height must be a positive number")
    if args.digits < 1:
        parser.error("--digits must be at least 1")
    if args.mains_tolerance <= 0:
        parser.error("--mains-tolerance must be a positive number")
    if args.start_oid is not None and args.order != "network":
        parser.error("--start-oid requires --order network")
    if args.disconnected_last and args.order != "network":
        parser.error("--disconnected-last requires --order network")
    if args.nc_suffix and args.order != "network":
        parser.error("--nc-suffix requires --order network")
    args.anchor_oid_set: set[int] = set()
    if args.anchor_oids:
        try:
            args.anchor_oid_set = {
                int(part) for part in args.anchor_oids.split(",") if part.strip()
            }
        except ValueError:
            parser.error("--anchor-oids must be a comma-separated list of integers")
    if args.renumber and not args.anchor_oid_set:
        parser.error("--renumber requires --anchor-oids (for example 56,57)")
    if args.anchor_oid_set and not args.renumber:
        parser.error("--anchor-oids requires --renumber")
    return args


def report_error(context: str, exc: BaseException) -> int:
    message = str(exc)
    print(f"error: {context}: {message}", file=sys.stderr)
    lowered = message.lower()
    if any(hint in lowered for hint in LOCK_HINTS):
        print(
            "The workspace appears to be locked. Close ArcGIS Pro (or any other "
            "application using this geodatabase) and try again.",
            file=sys.stderr,
        )
    return 2


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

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

    try:
        sr_name, unit_name = describe_units(args.feature_class)
        points = read_points(args.feature_class, args.field)
    except (RuntimeError, OSError) as exc:
        return report_error("reading the feature class", exc)

    missing = [p for p in points if is_missing(p.name)]
    already_named = [p for p in points if not is_missing(p.name)]
    if args.renumber:
        known_oids = {p.oid for p in points}
        unknown = args.anchor_oid_set - known_oids
        if unknown:
            print(
                f"error: --anchor-oids not found in {args.feature_class}: "
                f"{sorted(unknown)}",
                file=sys.stderr,
            )
            return 2
        already_named = [p for p in points if p.oid in args.anchor_oid_set]
        assignable = [p for p in points if p.oid not in args.anchor_oid_set]
    else:
        assignable = missing

    mains_fc = None
    mains = []
    mains_parts: list[list[tuple[float, float]]] = []
    if args.order == "network" or args.mains:
        mains_fc = args.mains or find_companion_mains(args.feature_class)
        if args.order == "network" and not mains_fc:
            print(
                "error: --order network needs a sewer-main feature class; "
                "pass --mains <feature_class>",
                file=sys.stderr,
            )
            return 2
        if mains_fc:
            if not arcpy.Exists(mains_fc):
                print(f"error: mains feature class not found: {mains_fc}", file=sys.stderr)
                return 2
            try:
                mains = read_mains(mains_fc)
            except (RuntimeError, OSError) as exc:
                return report_error("reading the sewer mains", exc)
            mains_parts = [vertices for _, parts in mains for vertices in parts]

    used = existing_numbers(already_named if args.renumber else points, args.prefix)
    named_oids = (
        set(args.anchor_oid_set) if args.renumber else {p.oid for p in already_named}
    )
    connected_oids: set[int] = set()
    start_oid: int | None = None
    start_note = ""
    if args.order == "network":
        graph = build_main_graph(points, mains, args.mains_tolerance)
        if not any(graph.values()):
            print(
                "error: no manholes were matched to the sewer mains; "
                "try a larger --mains-tolerance",
                file=sys.stderr,
            )
            return 2
        for component in connected_components(graph):
            if any(oid in named_oids for oid in component):
                connected_oids.update(component)

        if args.start_oid is not None and assignable:
            text = str(args.start_oid).strip()
            if text.lower() == "farthest":
                if not named_oids:
                    print(
                        "error: --start-oid farthest needs at least one "
                        "existing name to act as the sink",
                        file=sys.stderr,
                    )
                    return 2
                distances = network_distances(graph, named_oids)
                infinity = float("inf")
                candidates = [p.oid for p in assignable if distances[p.oid] < infinity]
                if not candidates:
                    print(
                        "error: no unnamed manhole is connected to the named "
                        "network",
                        file=sys.stderr,
                    )
                    return 2
                start_oid = max(candidates, key=lambda oid: (distances[oid], -oid))
                start_note = (
                    f"farthest from the sink = OID {start_oid} "
                    f"({distances[start_oid]:.0f} {unit_name or 'units'})"
                )
            else:
                try:
                    start_oid = int(text)
                except ValueError:
                    print(
                        f"error: --start-oid must be an OID or 'farthest', "
                        f"not {args.start_oid!r}",
                        file=sys.stderr,
                    )
                    return 2
                if start_oid not in {p.oid for p in points}:
                    print(
                        f"error: --start-oid {start_oid} is not a manhole in "
                        f"{args.feature_class}",
                        file=sys.stderr,
                    )
                    return 2
                if start_oid in named_oids:
                    print(
                        f"error: --start-oid {start_oid} already has a name "
                        f"({next(p.name for p in already_named if p.oid == start_oid)!r})",
                        file=sys.stderr,
                    )
                    return 2
                start_note = f"OID {start_oid}"
        try:
            ordered = order_network(
                points,
                named_oids,
                graph,
                start_oid,
                args.disconnected_last,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    elif args.order == "east":
        ordered = order_east(assignable)
    else:
        ordered = order_missing(assignable, args.row_height)
    assignments = build_assignments(ordered, used, args.prefix, args.digits)
    if args.order == "network" and args.nc_suffix:
        for assignment in assignments:
            if assignment.point.oid not in connected_oids:
                assignment.proposed += args.nc_suffix

    row_numbers = {row for _, row in ordered}
    pass_word = {"rows": "Rows", "east": "Passes", "network": "Groups"}[args.order]

    print(f"Feature class : {args.feature_class}")
    print(f"Field         : {args.field}")
    print(f"Spatial ref   : {sr_name}")
    print(f"Linear unit   : {unit_name} (used by --row-height)")
    print(f"Order         : {args.order}")
    if start_note:
        print(f"Start         : {start_note}")
    if args.order == "rows":
        print(f"Row height    : {args.row_height:g} {unit_name}")
    if mains_fc:
        print(
            f"Mains         : {mains_fc} "
            f"({len(mains)} features, tolerance {args.mains_tolerance:g} ft)"
        )
    print(
        f"Points        : {len(points)} examined, {len(assignable)} "
        f"{'to renumber' if args.renumber else 'missing'}, "
        f"{len(already_named)} {'anchors' if args.renumber else 'already named'}"
    )
    print(f"{pass_word:<13} : {len(row_numbers)}")
    print(f"Numbers in use: {sorted(used)}")
    if args.order == "network" and assignments and already_named:
        connected_assignments = [
            a for a in assignments if a.point.oid in connected_oids
        ] or assignments
        last = connected_assignments[-1]
        nearest = min(
            already_named,
            key=lambda n: math.hypot(last.point.x - n.x, last.point.y - n.y),
        )
        gap = math.hypot(last.point.x - nearest.x, last.point.y - nearest.y)
        print(
            f"Roll ends at  : {last.proposed} (OID {last.point.oid}, "
            f"{gap:.0f} {unit_name or 'units'} from {nearest.name})"
        )

    if assignments:
        print()
        print(
            "Numbering proposal (dry run)"
            if not args.apply
            else "Numbering proposal"
        )
        group_word = {"rows": "Row", "east": "Pass", "network": "Grp"}[args.order]
        header = (
            f"{'OID':>6}  {'Current':<12}  {'Proposed':<12}  "
            f"{'X':>16}  {'Y':>16}  {group_word:>4}"
        )
        print(header)
        print("-" * len(header))
        for assignment in assignments:
            p = assignment.point
            current = "(null)" if p.name is None else str(p.name)
            print(
                f"{p.oid:>6}  {current:<12.12}  {assignment.proposed:<12}  "
                f"{p.x:>16.1f}  {p.y:>16.1f}  {assignment.row:>4}"
            )
        print("-" * len(header))

    if already_named:
        print()
        print("Already named (unchanged):")
        for p in sorted(already_named, key=lambda p: str(p.name)):
            print(f"  OID {p.oid:>4}  {p.name}")
    else:
        print()
        print("Already named (unchanged): none")

    if args.report:
        write_report(args.report, assignments, already_named)
    if args.html_path:
        if args.order == "network":
            layout_note = (
                "sewer-main network; higher numbers approach the existing names"
            )
        elif args.order == "east":
            layout_note = "nearest eastern step, north-anchored passes"
        else:
            layout_note = (
                f"rows anchored every {args.row_height:g} "
                f"{unit_name or 'units'}"
            )
        try:
            write_html(
                args.html_path,
                args.feature_class,
                args.field,
                args.row_height,
                (sr_name, unit_name),
                points,
                assignments,
                already_named,
                layout_note=layout_note,
                show_bands=(args.order == "rows"),
                mains_parts=mains_parts or None,
            )
        except OSError as exc:
            print(f"warning: could not write HTML preview: {exc}", file=sys.stderr)

    written = 0
    skipped = 0
    if args.apply:
        if not assignments:
            print()
            print("No names to assign; nothing to apply. (Idempotent re-run.)")
        else:
            print()
            if not args.no_backup:
                try:
                    backup_geodatabase(args.feature_class)
                except (OSError, RuntimeError) as exc:
                    print(
                        "error: backup failed, so no names were written. "
                        "Close anything using the geodatabase and try again.",
                        file=sys.stderr,
                    )
                    print(f"       {exc}", file=sys.stderr)
                    return 2
            try:
                written, skipped = apply_assignments(
                    args.feature_class,
                    args.field,
                    assignments,
                    force=args.renumber,
                )
            except (RuntimeError, OSError) as exc:
                return report_error("updating names", exc)
            print(f"Applied: {written} name(s) written, {skipped} skipped.")
    else:
        print()
        print("Dry run: no changes written. Re-run with --apply to write names.")

    print()
    print("Summary")
    print(f"  examined      : {len(points)}")
    summary_label = "to renumber" if args.renumber else "missing"
    print(f"  {summary_label:<13} : {len(assignable)}")
    print(f"  already named : {len(already_named)}")
    print(f"  assigned      : {written if args.apply else len(assignments)}")
    print(f"  skipped       : {skipped}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
