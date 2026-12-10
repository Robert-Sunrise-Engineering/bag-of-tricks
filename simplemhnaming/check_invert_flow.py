#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Check that the proposed manhole numbering follows flow implied by invert-in.

For every pair of manholes joined by a main, the flow runs from the upstream
manhole (lower number / greater network distance from the sink) to the
downstream one.  Where both ends have a *sensical* invert-in elevation
(``INVERT1HIGHELEV`` in the ~5,000+ ft band, not the bogus ~50 ft values), the
upstream invert must be >= the downstream invert.  Anything else is reported.

The names are recomputed exactly as ``name_manholes.py`` proposes them —
including the invert-ranked NC groups — so what is printed is what ``--apply``
writes.  Exits 1 when there are violations, 0 otherwise.
"""

from __future__ import annotations

import sys

import name_manholes as nm

FC = r"C:\Users\user\projects\bag-of-tricks\simplemhnaming\scratch.gdb\SewerManholes"
FIELD = nm.DEFAULT_FIELD
INVERT_FIELD = nm.DEFAULT_INVERT_FIELD
ANCHORS = {56, 57}
TOLERANCE = nm.DEFAULT_MAINS_TOLERANCE


def main() -> int:
    points = nm.read_points(FC, FIELD)
    invert = nm.read_inverts(FC, INVERT_FIELD)

    mains_fc = nm.find_companion_mains(FC)
    mains = nm.read_mains(mains_fc)
    parts = [p for feature in mains for p in feature]
    graph = nm.build_main_graph(points, parts, TOLERANCE)
    distances = nm.network_distances(graph, ANCHORS)

    assignable = [p for p in points if p.oid not in ANCHORS]
    candidates = [p for p in assignable if distances[p.oid] < float("inf")]
    start = max(candidates, key=lambda p: (distances[p.oid], -p.oid))
    ordered = nm.order_network(points, ANCHORS, graph, start.oid, distances)
    ordered, _nc_notes = nm.reorder_nc(ordered, distances, graph, invert)
    assignments = nm.build_assignments(ordered, nm.existing_numbers(
        [p for p in points if p.oid in ANCHORS]
    ))
    name_of = {a.point.oid: a.proposed for a in assignments}
    for a in assignments:
        if distances[a.point.oid] == float("inf"):
            name_of[a.point.oid] = a.proposed + nm.NC_SUFFIX
    for oid in ANCHORS:
        name_of[oid] = next(p.label for p in points if p.oid == oid)

    n_sens = sum(1 for oid in graph if nm.sensible_invert(invert, oid) is not None)
    n_bogus = sum(
        1 for oid in graph
        if invert.get(oid) is not None and invert[oid] < nm.SENSICAL_INVERT_MIN
    )
    n_null = sum(1 for oid in graph if invert.get(oid) is None)
    print(f"Manholes: {len(graph)} total | invert-in sensible: {n_sens} | "
          f"bogus (<{nm.SENSICAL_INVERT_MIN:g} ft): {n_bogus} | null: {n_null}")

    checked = 0
    uncheckable = 0
    ok = 0
    violations: list[tuple[int, int, float, float, float, float]] = []
    for a, neighbours in graph.items():
        for b in neighbours:
            if a >= b:  # each edge once
                continue
            ia = nm.sensible_invert(invert, a)
            ib = nm.sensible_invert(invert, b)
            if ia is None or ib is None:
                uncheckable += 1
                continue
            da, db = distances[a], distances[b]
            if da == db:
                uncheckable += 1
                continue
            # Upstream = farther from the sink = lower name number.
            up, down = (a, b) if da > db else (b, a)
            i_up, i_down = (ia, ib) if da > db else (ib, ia)
            checked += 1
            if i_up >= i_down:
                ok += 1
            else:
                violations.append((
                    up, down, i_up, i_down,
                    abs(da - db), i_down - i_up,
                ))

    print(f"\nEdges with a sensible invert-in at BOTH ends: {checked}")
    print(f"  flow downhill (upstream invert >= downstream): {ok}")
    print(f"  VIOLATIONS (upstream invert < downstream)    : {len(violations)}")
    print(f"  not checkable (bogus/null/tied distance)     : {uncheckable}")

    if violations:
        violations.sort(key=lambda v: -v[5])
        print("\nWorst violations first "
              "(upstream invert < downstream invert => flow would run uphill):")
        header = (f"{'upstream':<12} {'downstream':<12} {'up_inv':>9} "
                  f"{'dn_inv':>9} {'pipe_ft':>8} {'rise_ft':>8}")
        print(header)
        print("-" * len(header))
        for up, down, i_up, i_down, run, rise in violations:
            print(f"{name_of[up]:<12} {name_of[down]:<12} {i_up:>9.2f} "
                  f"{i_down:>9.2f} {run:>8.1f} {rise:>8.2f}")

    # Long-range sanity: does invert-in trend downhill along the roll order?
    # Only consecutive numbers inside one group that a main actually joins are
    # compared — the roll interleaves branches, so other consecutive pairs say
    # nothing about flow, and across a group boundary a rise is expected.
    print("\nSensible invert-in by numbering position (first/last of each run):")
    seq = [a for a in assignments if nm.sensible_invert(invert, a.point.oid) is not None]
    if seq:
        value_of = {a.point.oid: nm.sensible_invert(invert, a.point.oid) for a in seq}
        print(f"  first: {name_of[seq[0].point.oid]} = {value_of[seq[0].point.oid]:.2f} ft")
        print(f"  last : {name_of[seq[-1].point.oid]} = {value_of[seq[-1].point.oid]:.2f} ft")
        pairs = [
            (a, b) for a, b in zip(seq, seq[1:])
            if a.group == b.group and b.point.oid in graph[a.point.oid]
        ]
        rises = sum(
            1 for a, b in pairs
            if value_of[b.point.oid] > value_of[a.point.oid] + 0.01
        )
        print(f"  pipe-adjacent consecutive numbers that rise downstream: "
              f"{rises} of {len(pairs)}")
    return 1 if violations else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - last-resort clean exit
        sys.exit(nm.report_error(exc))
