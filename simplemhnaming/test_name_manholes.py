#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Offline unit checks for the pure-Python logic in ``name_manholes.py``.

Runs with any Python 3 — ArcGIS Pro is not required.  ``name_manholes``
imports ``arcpy`` at module level but none of the tested functions call into
it, so when ``arcpy`` is not installed a stub module is injected first (never
as a file beside the scripts: an ``arcpy.py`` there would shadow the real
one when the scripts run inside ArcGIS Pro).

    python test_name_manholes.py

Exits 0 when every check passes, 1 otherwise.
"""

from __future__ import annotations

import sys
import types

try:
    import arcpy  # noqa: F401 - only to detect an ArcGIS Pro environment
except ImportError:
    _stub = types.ModuleType("arcpy")

    def _missing(name: str) -> object:
        raise AttributeError(
            f"arcpy.{name} is unavailable outside ArcGIS Pro; "
            "these tests must not call into arcpy"
        )

    _stub.__getattr__ = _missing
    sys.modules["arcpy"] = _stub

import name_manholes as nm


def check(label: str, ok: bool) -> bool:
    print(("PASS" if ok else "FAIL"), label)
    return ok


def main() -> int:
    results: list[bool] = []

    # --- building the network --------------------------------------------

    # A ring with a 0.5 ft seam gap: the wrap-around edge must be linked
    # (its weight is the left side of the square, 100 ft, seam included).
    ring = [(0, 0), (100, 0), (100, 100), (0, 100), (0, 0.5)]
    pts = [
        nm.Point(1, "A", 0, 0),
        nm.Point(2, "B", 50, 0),
        nm.Point(3, "C", 100, 50),
        nm.Point(4, "D", 50, 100),
    ]
    graph = nm.build_main_graph(pts, [ring], 10.0)
    results.append(check(
        "ring seam gap links last->first",
        4 in graph[1] and abs(graph[1][4] - 150.0) < 1e-6,
    ))
    results.append(check(
        "ring keeps consecutive links",
        graph[1][2] == 50.0 and graph[2][3] == 100.0,
    ))

    # An open part (ends far apart) must not get a wrap-around edge.
    open_line = [(0, 0), (100, 0), (100, 100)]
    graph = nm.build_main_graph(pts[:3], [open_line], 10.0)
    results.append(check("open part has no wrap edge", set(graph[1]) == {2}))

    # Projection onto a line: perpendicular foot, and clamping past the ends.
    distance, measure = nm.project_on_line(50, 10, [(0, 0), (100, 0)])
    results.append(check(
        "project_on_line finds the perpendicular foot",
        abs(distance - 10.0) < 1e-9 and abs(measure - 50.0) < 1e-9,
    ))
    distance, measure = nm.project_on_line(200, 0, [(0, 0), (100, 0)])
    results.append(check(
        "project_on_line clamps past the end",
        abs(distance - 100.0) < 1e-9 and abs(measure - 100.0) < 1e-9,
    ))

    # --- NC groups ranked by invert --------------------------------------

    # Node 2 (null invert) inherits its surveyed neighbour's mean; node 3
    # (bogus ~50 ft invert) is excluded and stays unknown.  Both visit
    # orders must agree.
    chain = {1: {2: 1.0}, 2: {1: 1.0, 3: 1.0}, 3: {2: 1.0}}
    invert = {1: 5300.0, 2: None, 3: 40.0}
    e1 = nm.effective_elevations([1, 2, 3], chain, invert)
    e2 = nm.effective_elevations([3, 2, 1], chain, invert)
    results.append(check("elevations are order-independent", e1 == e2))
    results.append(check(
        "null invert inherits surveyed neighbour mean",
        e1[2] == (5300.0, "neighbours"),
    ))
    results.append(check("bogus invert is excluded", e1[3] == (None, "none")))

    # reorder_nc: high invert first, and with no elevation data at all the
    # DFS post-order is kept (root 2 -> 1, 3, 2).
    p = {oid: nm.Point(oid, None, 0.0, float(oid)) for oid in (1, 2, 3)}
    ordered = [(p[1], 2), (p[2], 2), (p[3], 2)]
    off_network = {1: float("inf"), 2: float("inf"), 3: float("inf")}
    rebuilt, notes = nm.reorder_nc(
        ordered, off_network, chain, {1: 5100.0, 2: 5300.0, 3: 5200.0}
    )
    results.append(check(
        "NC group reordered high invert first",
        [point.oid for point, _ in rebuilt] == [2, 3, 1],
    ))
    results.append(check("NC reorder reports one note per group", len(notes) == 1))
    rebuilt, _ = nm.reorder_nc(ordered, off_network, chain, {})
    results.append(check(
        "NC group without inverts keeps DFS order",
        [point.oid for point, _ in rebuilt] == [1, 3, 2],
    ))

    # An anchor-connected group must never move, whatever the inverts say.
    on_network = {1: 20.0, 2: 10.0, 3: 0.0}
    rebuilt, notes = nm.reorder_nc(
        [(p[1], 1), (p[2], 1), (p[3], 1)],
        on_network,
        chain,
        {1: 5100.0, 2: 5300.0, 3: 5200.0},
    )
    results.append(check(
        "connected group keeps the network order",
        [point.oid for point, _ in rebuilt] == [1, 2, 3] and notes == [],
    ))

    # --- numbering -------------------------------------------------------

    # A line ending at the anchor: farthest manhole first, sink-adjacent
    # last, deterministic, and the anchor's own number is skipped.
    line = {1: {2: 20.0}, 2: {1: 20.0, 3: 20.0}, 3: {2: 20.0}}
    points = [p[1], p[2], nm.Point(3, "MH-300", 0.0, 3.0)]
    distances = nm.network_distances(line, {3})
    ordered = nm.order_network(points, {3}, line, 1, distances)
    results.append(check(
        "roll runs farthest -> sink",
        [point.oid for point, _ in ordered] == [1, 2],
    ))
    again = nm.order_network(points, {3}, line, 1, nm.network_distances(line, {3}))
    results.append(check("ordering is deterministic", ordered == again))
    assignments = nm.build_assignments(ordered, nm.existing_numbers([points[2]]))
    results.append(check(
        "names ascend in roll order",
        [a.proposed for a in assignments] == ["MH-001", "MH-002"],
    ))
    results.append(check(
        "existing_numbers takes only MH-<digits> anchors",
        nm.existing_numbers([points[2], nm.Point(9, "X-9", 0.0, 0.0)]) == {300},
    ))

    print()
    print("all passed" if all(results) else "FAILURES PRESENT")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
