#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Number manholes deterministically along the sewer-main network.

The convention:

* Start at the manhole with the greatest network distance from the existing
  names (the sink).
* Follow the mains in flow order, so every junction is numbered after all of
  the manholes upstream of it, and finish at the sink.
* Number manholes on the connected main network first.
* Number manholes that are not connected to the main network last, with an
  ``NC`` suffix (MH-099NC, MH-100NC, ...), ordered by invert-in where the
  surveyed elevations say which way is downhill.
* Never change the anchor manholes (typically MH-300 / MH-301).

Every non-anchor name is recomputed, so this is also a renumbering tool.  The
default is a dry run; ``--apply`` writes the names and backs up the file
geodatabase first.

Run with the ArcGIS Pro Python environment::

    "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\envs\\arcgispro-py3\\python.exe" ^
        name_manholes.py scratch.gdb\\SewerManholes ^
        --anchor-oids 56,57 --report preview.csv --html preview.html
"""

from __future__ import annotations

import argparse
import bisect
import csv
import heapq
import math
import os
import re
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime as _DateTime
from html import escape

import arcpy

DEFAULT_FIELD = "SSMHNAME"
DEFAULT_INVERT_FIELD = "INVERT1HIGHELEV"
DEFAULT_MAINS_TOLERANCE = 10.0
PREFIX = "MH-"
DIGITS = 3
NC_SUFFIX = "NC"
# Invert-in values at or above this are real surveyed elevations; anything
# below is one of the bogus (~50 ft) entries and is not used to infer flow.
SENSICAL_INVERT_MIN = 1000.0

# Messages that mean the geodatabase is probably open in another application.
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

    @property
    def label(self) -> str:
        """The current name as text (empty when null)."""
        return "" if self.name is None else str(self.name)


@dataclass
class Assignment:
    """A proposed name for one manhole."""

    point: Point
    proposed: str
    group: int


# ---------------------------------------------------------------------------
# Reading the feature classes
# ---------------------------------------------------------------------------


def describe_units(fc: str) -> tuple[str, str]:
    """Return (spatial reference name, linear unit name) for the feature class."""
    desc = arcpy.Describe(fc)
    spatial_reference = desc.spatialReference
    return spatial_reference.name, spatial_reference.linearUnitName


def read_points(fc: str, field: str) -> list[Point]:
    """Read every feature's OID, current name and XY position.

    Features without geometry are skipped (and reported) so a null shape
    cannot crash the run or distort the network.
    """
    points: list[Point] = []
    skipped = 0
    with arcpy.da.SearchCursor(fc, ["OID@", field, "SHAPE@XY"]) as cursor:
        for oid, name, xy in cursor:
            if xy is None:
                skipped += 1
                continue
            x, y = xy
            points.append(Point(oid=oid, name=name, x=float(x), y=float(y)))
    if skipped:
        print(
            f"warning: skipped {skipped} feature(s) with null geometry; "
            "they will not be renamed.",
            file=sys.stderr,
        )
    return points


def polyline_parts(geom) -> list[list[tuple[float, float]]]:
    """Extract each part of a polyline as a list of XY vertices.

    A part must hold at least two vertices to describe a segment; anything
    shorter is dropped.
    """
    parts = []
    for part in geom:
        vertices = [(p.X, p.Y) for p in part]
        if len(vertices) >= 2:
            parts.append(vertices)
    return parts


def read_mains(fc: str) -> list[list[list[tuple[float, float]]]]:
    """Read polylines as ``[[part_vertices, ...], ...]``, one list per feature."""
    mains = []
    with arcpy.da.SearchCursor(fc, ["SHAPE@"]) as cursor:
        for (geom,) in cursor:
            if geom is None:
                continue
            parts = polyline_parts(geom)
            if parts:
                mains.append(parts)
    return mains


def read_inverts(fc: str, field: str = DEFAULT_INVERT_FIELD) -> dict[int, float | None]:
    """Read every feature's invert-in elevation by OID."""
    inverts: dict[int, float | None] = {}
    with arcpy.da.SearchCursor(fc, ["OID@", field]) as cursor:
        for oid, value in cursor:
            inverts[oid] = value
    return inverts


def sensible_invert(invert: dict[int, float | None], oid: int) -> float | None:
    """The manhole's invert-in when it is in the sensical band, else None."""
    value = invert.get(oid)
    if value is None or value < SENSICAL_INVERT_MIN:
        return None
    return float(value)


def find_companion_mains(fc: str) -> str | None:
    """Look for a conventional gravity-mains feature class beside ``fc``."""
    # arcpy.ListFeatureClasses() returns nothing for a relative workspace, so
    # the path is always made absolute.
    workspace = os.path.abspath(arcpy.Describe(fc).path)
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


# ---------------------------------------------------------------------------
# Building the network
# ---------------------------------------------------------------------------


def project_on_line(
    px: float, py: float, vertices: list[tuple[float, float]]
) -> tuple[float, float]:
    """Return ``(distance, distance_along)`` from a point to a polyline."""
    best = (float("inf"), 0.0)
    along = 0.0
    for (x1, y1), (x2, y2) in zip(vertices, vertices[1:]):
        dx, dy = x2 - x1, y2 - y1
        segment_sq = dx * dx + dy * dy
        segment_len = math.sqrt(segment_sq)
        if segment_sq == 0:
            t = 0.0
        else:
            t = ((px - x1) * dx + (py - y1) * dy) / segment_sq
            t = max(0.0, min(1.0, t))
        qx, qy = x1 + t * dx, y1 + t * dy
        distance = math.hypot(px - qx, py - qy)
        measure = along + t * segment_len
        if distance < best[0]:
            best = (distance, measure)
        along += segment_len
    return best


def build_main_graph(
    points: list[Point],
    mains_parts: list[list[tuple[float, float]]],
    tolerance: float,
) -> dict[int, dict[int, float]]:
    """Connect manholes that are consecutive along the same main.

    Returns an adjacency map ``oid -> {neighbour_oid: distance_along_main}``.
    """
    graph: dict[int, dict[int, float]] = {p.oid: {} for p in points}
    # Sort points by X so each main only projects points whose X falls within
    # its bounding box (plus tolerance) instead of every point.  This stops the
    # common case from growing quadratically on larger networks.
    ordered_points = sorted((p.x, p.y, p.oid) for p in points)
    xs = [x for x, _y, _oid in ordered_points]
    def link(a: int, b: int, weight: float) -> None:
        if b not in graph[a] or weight < graph[a][b]:
            graph[a][b] = weight
            graph[b][a] = weight

    for vertices in mains_parts:
        min_x = min(v[0] for v in vertices) - tolerance
        max_x = max(v[0] for v in vertices) + tolerance
        min_y = min(v[1] for v in vertices) - tolerance
        max_y = max(v[1] for v in vertices) + tolerance
        hits = []
        for x, y, oid in ordered_points[
            bisect.bisect_left(xs, min_x) : bisect.bisect_right(xs, max_x)
        ]:
            if min_y <= y <= max_y:
                distance, measure = project_on_line(x, y, vertices)
                if distance <= tolerance:
                    hits.append((measure, oid))
        hits.sort()

        for (measure_a, a), (measure_b, b) in zip(hits, hits[1:]):
            if a != b:
                link(a, b, abs(measure_b - measure_a))
        # A part that closes on itself (A -> B -> C -> A) has no
        # consecutive pair for its final segment, so its last and first
        # manhole are linked along the remainder of the line.  Digitized
        # rings rarely close to the last decimal, so a seam gap up to the
        # manhole tolerance still counts as closed; the gap itself is part
        # of the wrap-around distance.
        gap = math.dist(vertices[0], vertices[-1])
        closes = gap <= tolerance
        if closes and len(hits) >= 2 and hits[0][1] != hits[-1][1]:
            part_length = sum(
                math.dist(start, end) for start, end in zip(vertices, vertices[1:])
            )
            a, b = hits[-1][1], hits[0][1]
            link(a, b, gap + part_length - hits[-1][0] + hits[0][0])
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
    graph: dict[int, dict[int, float]], root: int, allowed: set[int]
) -> list[int]:
    """Depth-first post-order: children before parents, root last."""
    order: list[int] = []
    visited = {root}
    stack = [(root, iter(sorted(graph[root])))]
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


def order_network(
    points: list[Point],
    anchor_oids: set[int],
    graph: dict[int, dict[int, float]],
    start_oid: int,
    distances: dict[int, float],
) -> list[tuple[Point, int]]:
    """Roll numbers through the network, upstream to downstream.

    The component holding ``start_oid`` is numbered first.  Within an
    anchor-connected component, manholes are ordered by descending network
    distance from the sink, so the farthest manhole comes first and the
    sink-adjacent manhole last.  Unlike a DFS post-order — which is only a
    topological order for a tree — this stays correct when the mains contain
    loops.  Components with no anchor are numbered last, rooted at their
    highest-degree manhole.
    """
    by_oid = {p.oid: p for p in points}
    components = connected_components(graph)
    rooted = [c for c in components if not anchor_oids.isdisjoint(c)]
    outer = [c for c in components if anchor_oids.isdisjoint(c)]
    rooted.sort(key=lambda c: -len(c))
    outer.sort(key=min)

    def sequence(component: list[int]) -> list[int]:
        if anchor_oids.isdisjoint(component):
            order = dfs_postorder(
                graph, min(component, key=lambda oid: (-len(graph[oid]), oid)),
                set(component),
            )
        else:
            # Distance from the sink decreases downstream, so descending
            # distance is a valid flow order even when mains form loops.
            order = sorted(component, key=lambda oid: (-distances[oid], oid))
        return [oid for oid in order if oid not in anchor_oids]

    start_component = next(c for c in rooted if start_oid in c)
    groups = [start_component] + [c for c in rooted if c is not start_component]
    groups.extend(outer)

    ordered: list[tuple[Point, int]] = []
    for group, component in enumerate(groups, start=1):
        ordered.extend((by_oid[oid], group) for oid in sequence(component))
    return ordered


# ---------------------------------------------------------------------------
# NC groups ranked by invert
# ---------------------------------------------------------------------------


def effective_elevations(
    component: list[int],
    graph: dict[int, dict[int, float]],
    invert: dict[int, float | None],
) -> dict[int, tuple[float | None, str]]:
    """Map each manhole to ``(elevation, source)`` within one NC component.

    ``source`` is ``"invert"`` (its own sensible value), ``"neighbours"``
    (mean of sensible neighbours) or ``"none"`` (no information).  The mean
    uses only the neighbours' own surveyed values — never values inferred
    for other manholes — so the result does not depend on visit order.
    """
    elev: dict[int, tuple[float | None, str]] = {}
    for oid in component:
        value = sensible_invert(invert, oid)
        elev[oid] = (value, "invert" if value is not None else "none")
    surveyed = {
        oid: value for oid, (value, source) in elev.items() if source == "invert"
    }
    for oid in component:
        if elev[oid][1] != "none":
            continue
        neighbours = [surveyed[n] for n in graph[oid] if n in surveyed]
        if neighbours:
            elev[oid] = (sum(neighbours) / len(neighbours), "neighbours")
    return elev


def nc_sequence(
    component: list[int],
    graph: dict[int, dict[int, float]],
    invert: dict[int, float | None],
) -> tuple[list[int], dict[int, tuple[float | None, str]]]:
    """Order one NC component upstream -> downstream: high invert first.

    A component with no sink has no network flow order, so the invert-in
    gives the flow back where it is sensical: water runs from the high
    invert to the low one.  Manholes without any elevation information
    keep their DFS post-order relative to each other and sort after the
    elevated ones.
    """
    root = min(component, key=lambda oid: (-len(graph[oid]), oid))
    dfs = dfs_postorder(graph, root, set(component))
    dfs_index = {oid: i for i, oid in enumerate(dfs)}
    elev = effective_elevations(component, graph, invert)

    def key(oid: int) -> tuple[int, float, int]:
        value, _source = elev[oid]
        if value is None:
            return (1, 0.0, dfs_index[oid])  # unknowns last, DFS order
        return (0, -value, dfs_index[oid])    # high invert first

    return sorted(component, key=key), elev


def reorder_nc(
    ordered: list[tuple[Point, int]],
    distances: dict[int, float],
    graph: dict[int, dict[int, float]],
    invert: dict[int, float | None],
) -> tuple[list[tuple[Point, int]], list[str]]:
    """Reorder the NC groups of ``ordered`` by invert; return notes.

    Anchor-connected groups (and any group with network distance from the
    anchors) keep the order ``order_network`` gave them, so the connected
    numbering never moves.
    """
    groups: dict[int, list[Point]] = {}
    for point, group in ordered:
        groups.setdefault(group, []).append(point)

    notes: list[str] = []
    rebuilt: list[tuple[Point, int]] = []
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
        notes.append(f"NC group {group}: " + " -> ".join(steps))
    return rebuilt, notes


# ---------------------------------------------------------------------------
# Assigning names
# ---------------------------------------------------------------------------


def existing_numbers(points: list[Point]) -> set[int]:
    """Integers already used by anchor names matching ``MH-<digits>``."""
    pattern = re.compile(rf"{re.escape(PREFIX)}(\d+)")
    used: set[int] = set()
    for p in points:
        if p.name is None:
            continue
        match = pattern.fullmatch(str(p.name).strip())
        if match:
            used.add(int(match.group(1)))
    return used


def build_assignments(
    ordered: list[tuple[Point, int]], used: set[int]
) -> list[Assignment]:
    """Assign the next unused numbers, skipping anchor numbers."""
    used = set(used)
    assignments: list[Assignment] = []
    number = 1
    for point, group in ordered:
        while number in used:
            number += 1
        name = PREFIX + format(number, f"0{DIGITS}d")
        assignments.append(Assignment(point=point, proposed=name, group=group))
        used.add(number)
        number += 1
    return assignments


def propose_names(
    points: list[Point],
    anchor_oids: set[int],
    graph: dict[int, dict[int, float]],
    distances: dict[int, float],
    invert: dict[int, float | None],
) -> tuple[list[Assignment], list[str]]:
    """Order the network and assign names, returning (assignments, NC notes).

    Shared by ``main`` and ``check_invert_flow``: start at the manhole
    farthest from the anchors, roll through the network, reorder the
    off-network groups by invert, assign numbers, and tag off-network names
    with the ``NC`` suffix.
    """
    assignable = [p for p in points if p.oid not in anchor_oids]
    candidates = [p for p in assignable if distances[p.oid] < float("inf")]
    start = max(candidates, key=lambda p: (distances[p.oid], -p.oid))
    ordered = order_network(points, anchor_oids, graph, start.oid, distances)
    ordered, nc_notes = reorder_nc(ordered, distances, graph, invert)
    anchors = [p for p in points if p.oid in anchor_oids]
    assignments = build_assignments(ordered, existing_numbers(anchors))
    for assignment in assignments:
        if math.isinf(distances[assignment.point.oid]):
            assignment.proposed += NC_SUFFIX
    return assignments, nc_notes


def roll_ends(
    assignments: list[Assignment],
    anchors: list[Point],
    graph: dict[int, dict[int, float]],
) -> list[tuple[int, Assignment, Point, float]]:
    """Return ``(group, last, anchor, gap)`` for each anchor-connected roll.

    ``assignments`` are already in roll order, so the final assignment of
    each group is where that group's numbering ends — the manhole beside the
    sink.  One entry is returned per anchor-connected component, measured to
    the nearest anchor in the *same* network (a nearby anchor in a separate
    network is never reported).
    """
    anchor_oids = {p.oid for p in anchors}
    last_by_group: dict[int, Assignment] = {}
    for assignment in assignments:
        last_by_group[assignment.group] = assignment
    ends: list[tuple[int, Assignment, Point, float]] = []
    for group in sorted(last_by_group):
        last = last_by_group[group]
        # Anchors reachable from the last manhole of the roll.
        seen = {last.point.oid}
        stack = [last.point.oid]
        found: set[int] = set()
        while stack:
            node = stack.pop()
            if node in anchor_oids:
                found.add(node)
            for neighbour in graph[node]:
                if neighbour not in seen:
                    seen.add(neighbour)
                    stack.append(neighbour)
        if not found:
            continue
        nearest = min(
            (n for n in anchors if n.oid in found),
            key=lambda n: math.hypot(last.point.x - n.x, last.point.y - n.y),
        )
        gap = math.hypot(last.point.x - nearest.x, last.point.y - nearest.y)
        ends.append((group, last, nearest, gap))
    return ends


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def write_report(
    path: str, assignments: list[Assignment], anchors: list[Point]
) -> None:
    """Write the full current -> proposed mapping."""
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["OID", "CurrentName", "ProposedName", "WillChange", "X", "Y", "Group"]
        )
        for assignment in assignments:
            p = assignment.point
            current = p.label
            writer.writerow(
                [
                    p.oid,
                    current,
                    assignment.proposed,
                    "yes" if current != assignment.proposed else "no",
                    f"{p.x:.3f}",
                    f"{p.y:.3f}",
                    assignment.group,
                ]
            )
        for p in sorted(anchors, key=lambda p: str(p.name)):
            writer.writerow(
                [
                    p.oid,
                    p.label,
                    p.label,
                    "no",
                    f"{p.x:.3f}",
                    f"{p.y:.3f}",
                    "",
                ]
            )
    print(f"Wrote report: {path}")


def write_html(
    path: str,
    fc: str,
    field: str,
    units: tuple[str, str],
    tolerance: float,
    points: list[Point],
    assignments: list[Assignment],
    anchors: list[Point],
    mains_parts: list[list[tuple[float, float]]],
    start_note: str,
) -> None:
    """Write a labeled SVG scatter with the mains drawn underneath."""
    xs = [p.x for p in points]
    ys = [p.y for p in points]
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

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width:.1f} '
        f'{height:.1f}" width="100%" style="max-width:{width:.0f}px;height:auto">',
        f'<rect x="0" y="0" width="{width:.1f}" height="{height:.1f}" fill="#ffffff"/>',
    ]

    for vertices in mains_parts:
        commands = " ".join(
            f"{'M' if i == 0 else 'L'}{sx(x):.1f},{sy(y):.1f}"
            for i, (x, y) in enumerate(vertices)
        )
        parts.append(
            f'<path d="{commands}" fill="none" stroke="#aebbc8" '
            f'stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>'
        )

    for assignment in assignments:
        p = assignment.point
        cx, cy = sx(p.x), sy(p.y)
        parts.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3.4" fill="#1f6fb2" '
            f'stroke="#ffffff" stroke-width="0.8">'
            f'<title>OID {p.oid}: {escape(assignment.proposed)} '
            f'({p.x:.1f}, {p.y:.1f}) group {assignment.group}</title></circle>'
        )
        parts.append(
            f'<text x="{cx + 5:.1f}" y="{cy - 3:.1f}" '
            f'font-family="Segoe UI, sans-serif" font-size="9.5" fill="#1a3b57">'
            f'{escape(assignment.proposed)}</text>'
        )

    for p in anchors:
        cx, cy = sx(p.x), sy(p.y)
        label = p.label
        parts.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="4.6" fill="#d97706" '
            f'stroke="#ffffff" stroke-width="1">'
            f'<title>OID {p.oid}: {escape(label)} ({p.x:.1f}, {p.y:.1f}) '
            f'anchor</title></circle>'
        )
        parts.append(
            f'<text x="{cx + 7:.1f}" y="{cy - 4:.1f}" '
            f'font-family="Segoe UI, sans-serif" font-size="10.5" '
            f'font-weight="600" fill="#8a4b00">{escape(label)}</text>'
        )

    parts.append("</svg>")

    sr_name, unit_label = units
    groups = len({a.group for a in assignments})
    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Manhole numbering preview</title>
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
<h1>Manhole numbering preview</h1>
<p class="meta"><code>{escape(fc)}</code> &middot; field <code>{escape(field)}</code>
&middot; mains within {tolerance:g} {escape(unit_label)}
&middot; {escape(start_note)} &middot; {escape(sr_name)}</p>
<ul class="legend">
  <li><span class="swatch" style="background:#1f6fb2"></span>proposed name ({len(assignments)})</li>
  <li><span class="swatch" style="background:#d97706;width:13px;height:13px"></span>anchor, unchanged ({len(anchors)})</li>
  <li><span style="display:inline-block;width:16px;height:2px;background:#aebbc8;margin-right:6px;vertical-align:3px"></span>sewer main</li>
</ul>
<div class="grid">
{chr(10).join(parts)}
</div>
<table>
  <tr><td class="label">Examined</td><td>{len(points)}</td></tr>
  <tr><td class="label">To renumber</td><td>{len(assignments)}</td></tr>
  <tr><td class="label">Anchors</td><td>{len(anchors)}</td></tr>
  <tr><td class="label">Groups</td><td>{groups}</td></tr>
</table>
</body>
</html>
"""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(document)
    print(f"Wrote HTML preview: {path}")


# ---------------------------------------------------------------------------
# Writing names
# ---------------------------------------------------------------------------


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
    counter = 2
    while os.path.exists(destination):
        destination = os.path.join(
            os.path.dirname(workspace), f"{stem}_backup_{stamp}_{counter}.gdb"
        )
        counter += 1
    print(f"Backing up {workspace}")
    print(f"        -> {destination}")
    shutil.copytree(
        workspace, destination, ignore=shutil.ignore_patterns("*.lock")
    )
    return destination


def apply_assignments(
    fc: str, field: str, assignments: list[Assignment]
) -> tuple[int, int]:
    """Write every changed name inside an edit session.

    Manholes whose name already equals the proposal are left untouched, so
    they do not show up as edited.
    """
    proposed_by_oid = {a.point.oid: a.proposed for a in assignments}
    workspace = arcpy.Describe(fc).path
    written = 0

    editor = arcpy.da.Editor(workspace)
    editor.startEditing(False, False)  # (with_undo=False, multiuser_mode=False)
    operation_started = False
    saved = False
    try:
        editor.startOperation()
        operation_started = True
        with arcpy.da.UpdateCursor(fc, ["OID@", field]) as cursor:
            for row in cursor:
                oid, _current = row
                if oid in proposed_by_oid and row[1] != proposed_by_oid[oid]:
                    row[1] = proposed_by_oid[oid]
                    cursor.updateRow(row)
                    written += 1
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
    return written, len(assignments) - written


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Number manholes deterministically along the sewer-main network, "
            "starting at the manhole farthest from the sink and finishing at "
            "the anchor manholes.  Off-network manholes get an NC suffix."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("feature_class", help="Path to the manhole point feature class")
    parser.add_argument(
        "--field", default=DEFAULT_FIELD, help="Manhole-name field to rewrite"
    )
    parser.add_argument(
        "--mains",
        metavar="FEATURE_CLASS",
        help=(
            "Sewer-main line feature class; auto-detected as "
            "SewerGravityMains/SewerMains if omitted"
        ),
    )
    parser.add_argument(
        "--mains-tolerance",
        type=float,
        default=DEFAULT_MAINS_TOLERANCE,
        help="Distance within which a manhole is considered on a main",
    )
    parser.add_argument(
        "--anchor-oids",
        required=True,
        metavar="OID[,OID...]",
        help=(
            "Comma-separated OIDs of the existing named manholes (the sink). "
            "These are never renamed"
        ),
    )
    parser.add_argument(
        "--report", metavar="CSV", help="Write the full OID -> name mapping to CSV"
    )
    parser.add_argument(
        "--html", dest="html_path", metavar="HTML",
        help="Write a labeled SVG scatter preview to HTML",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the names (default is a dry run)",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip the automatic geodatabase backup when applying",
    )
    args = parser.parse_args(argv)
    if args.mains_tolerance <= 0:
        parser.error("--mains-tolerance must be a positive number")
    try:
        args.anchor_oid_set = {
            int(part) for part in args.anchor_oids.split(",") if part.strip()
        }
    except ValueError:
        parser.error("--anchor-oids must be a comma-separated list of integers")
    if not args.anchor_oid_set:
        parser.error("--anchor-oids must contain at least one OID")
    return args


def report_error(exc: BaseException) -> int:
    """Print an error, with a hint when it looks like a workspace lock."""
    message = str(exc)
    print(f"error: {message}", file=sys.stderr)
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

    sr_name, unit_name = describe_units(args.feature_class)
    unit_label = unit_name or "units"
    points = read_points(args.feature_class, args.field)
    # Optional: where the invert-in field exists it gives NC groups a flow
    # order; without it they keep the DFS order.
    invert: dict[int, float | None] = (
        read_inverts(args.feature_class, DEFAULT_INVERT_FIELD)
        if DEFAULT_INVERT_FIELD.lower() in field_names
        else {}
    )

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

    mains_fc = args.mains or find_companion_mains(args.feature_class)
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

    mains = read_mains(mains_fc)
    mains_parts = [vertices for parts in mains for vertices in parts]

    graph = build_main_graph(points, mains_parts, args.mains_tolerance)
    if not any(graph.values()):
        print(
            "error: no manholes were matched to the sewer mains; "
            "try a larger --mains-tolerance",
            file=sys.stderr,
        )
        return 2

    distances = network_distances(graph, args.anchor_oid_set)
    candidates = [
        p for p in assignable if distances[p.oid] < float("inf")
    ]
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

    assignments, nc_notes = propose_names(
        points, args.anchor_oid_set, graph, distances, invert
    )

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
    print(f"Numbers in use: {sorted(existing_numbers(anchors))}")

    if nc_notes:
        print()
        print("NC groups ordered by invert-in (high -> low):")
        for note in nc_notes:
            print(f"  {note}")

    for index, (_group, last, nearest, gap) in enumerate(
        roll_ends(assignments, anchors, graph)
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
        if a.proposed != a.point.label and math.isinf(distances[a.point.oid])
    ]
    if nc_changes:
        print()
        print("NC renames:")
        for a in nc_changes:
            value = sensible_invert(invert, a.point.oid)
            shown = "n/a" if value is None else f"{value:.2f}"
            print(
                f"  OID {a.point.oid:>4}  {a.point.label} -> {a.proposed}  "
                f"(invert-in {shown})"
            )

    print()
    print("Anchors (unchanged):")
    for p in sorted(anchors, key=lambda p: str(p.name)):
        print(f"  OID {p.oid:>4}  {p.name}")

    if args.report:
        try:
            write_report(args.report, assignments, anchors)
        except OSError as exc:
            print(f"warning: could not write report: {exc}", file=sys.stderr)
    if args.html_path:
        try:
            write_html(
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
                backup_geodatabase(args.feature_class)
            except Exception as exc:  # noqa: BLE001 - nothing has been written
                print(
                    "error: backup failed, so no names were written. "
                    "Close anything using the geodatabase and try again.",
                    file=sys.stderr,
                )
                print(f"       {exc}", file=sys.stderr)
                return 2
        written, skipped = apply_assignments(args.feature_class, args.field, assignments)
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
        sys.exit(report_error(exc))
