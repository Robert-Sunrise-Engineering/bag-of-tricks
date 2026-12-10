#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Check that every sewer main is digitized downstream: start -> end.

For each main, the manholes within ``--mains-tolerance`` are projected onto
the line.  The manhole nearest the start vertex must be the *upstream* one
of the pair and the manhole nearest the end vertex the *downstream* one.

The validated flow direction of a pair comes from:

* network distance from the sink, when both manholes are connected to the
  anchor network (this is what the naming follows);
* the sensible invert-in elevations, for pairs the network cannot order
  (the off-network NC components).

Where the two sources disagree, the pipe is flagged separately — the known
exception is the MH-098 / MH-096 pair, where the invert runs 0.36 ft against
the pipe direction.

Exits 1 when any main is REVERSED, 0 otherwise.
"""

from __future__ import annotations

import argparse
import math
import sys

import arcpy

import name_manholes as nm

DEFAULT_MAINS = "SewerGravityMains"


def read_mains_with_oid(fc: str) -> list[tuple[int, str | None, list[list[tuple[float, float]]]]]:
    """Read ``(OID, FACILITYID, [part_vertices, ...])`` for every main."""
    mains = []
    fields = [f.name for f in arcpy.ListFields(fc)]
    extra = "FACILITYID" if "FACILITYID" in {f.upper() for f in fields} else None
    with arcpy.da.SearchCursor(fc, ["OID@"] + ([extra] if extra else []) + ["SHAPE@"]) as cursor:
        for row in cursor:
            oid, fid, geom = row[0], row[1] if extra else None, row[-1]
            if geom is None:
                continue
            parts = []
            for part in geom:
                vertices = [(p.X, p.Y) for p in part]
                if len(vertices) >= 2:
                    parts.append(vertices)
            if parts:
                mains.append((oid, fid, parts))
    return mains


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check that mains are digitized in the flow direction.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("feature_class", help="Path to the manhole point feature class")
    parser.add_argument("--mains", metavar="FEATURE_CLASS", help="Main-line class")
    parser.add_argument(
        "--mains-tolerance", type=float, default=nm.DEFAULT_MAINS_TOLERANCE,
        help="Distance within which a manhole counts as being on a main",
    )
    parser.add_argument(
        "--anchor-oids", required=True, metavar="OID[,OID...]",
        help="Comma-separated OIDs of the sink manholes (as for name_manholes.py)",
    )
    parser.add_argument("--report", metavar="CSV", help="Write the per-main result to CSV")
    args = parser.parse_args(argv)
    try:
        args.anchor_oid_set = {
            int(p) for p in args.anchor_oids.split(",") if p.strip()
        }
    except ValueError:
        parser.error("--anchor-oids must be a comma-separated list of integers")
    if not args.anchor_oid_set:
        parser.error("--anchor-oids must contain at least one OID")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if not arcpy.Exists(args.feature_class):
        print(f"error: feature class not found: {args.feature_class}", file=sys.stderr)
        return 2

    points = nm.read_points(args.feature_class, "SSMHNAME")
    invert = nm.read_inverts(args.feature_class, nm.DEFAULT_INVERT_FIELD)

    mains_fc = args.mains or nm.find_companion_mains(args.feature_class)
    if not mains_fc or not arcpy.Exists(mains_fc):
        print(f"error: mains feature class not found: {mains_fc}", file=sys.stderr)
        return 2

    mains = read_mains_with_oid(mains_fc)
    mains_parts = [v for _oid, _fid, parts in mains for v in parts]
    graph = nm.build_main_graph(points, mains_parts, args.mains_tolerance)
    distances = nm.network_distances(graph, args.anchor_oid_set)
    name_of = {p.oid: p.label or f"OID {p.oid}" for p in points}

    def sensible(oid: int) -> float | None:
        return nm.sensible_invert(invert, oid)

    def flow_direction(a: int, b: int) -> tuple[int, int, str] | None:
        """Return (upstream, downstream, source) for the pair, or None."""
        da, db = distances.get(a, float("inf")), distances.get(b, float("inf"))
        net = None
        if not math.isinf(da) and not math.isinf(db) and da != db:
            net = (a, b) if da > db else (b, a)
        ia, ib = sensible(a), sensible(b)
        inv = None
        if ia is not None and ib is not None and ia != ib:
            inv = (a, b) if ia > ib else (b, a)
        if net:
            return (*net, "network")
        if inv:
            return (*inv, "invert")
        return None

    results = []
    forward = reversed_ = unknown = short = 0
    conflicts: list[tuple] = []

    for oid, fid, parts in mains:
        part_rows = []
        for part_index, vertices in enumerate(parts):
            # Only project manholes whose X/Y falls in the part's bounding box
            # (plus tolerance), as build_main_graph does.
            min_x = min(v[0] for v in vertices) - args.mains_tolerance
            max_x = max(v[0] for v in vertices) + args.mains_tolerance
            min_y = min(v[1] for v in vertices) - args.mains_tolerance
            max_y = max(v[1] for v in vertices) + args.mains_tolerance
            hits = []
            for point in points:
                if not (min_x <= point.x <= max_x and min_y <= point.y <= max_y):
                    continue
                distance, measure = nm.project_on_line(point.x, point.y, vertices)
                if distance <= args.mains_tolerance:
                    hits.append((measure, point.oid, distance))
            ordered = sorted(hits)  # by measure along the part

            if len(ordered) < 2:
                short += 1
                part_rows.append({
                    "part": part_index, "status": "too few manholes",
                    "first": ordered[0][1] if ordered else None, "last": None,
                })
                continue

            first, last = ordered[0][1], ordered[-1][1]
            direction = flow_direction(first, last)
            if direction is None:
                unknown += 1
                part_rows.append({
                    "part": part_index, "status": "undeterminable",
                    "first": first, "last": last,
                })
                continue

            upstream, downstream, source = direction
            # invert vs network disagreement on this pair?
            ia, ib = sensible(first), sensible(last)
            if (
                source == "network"
                and ia is not None and ib is not None and ia != ib
                and ((ia > ib) != (upstream == first))
            ):
                conflicts.append((first, last, ia, ib, oid))

            if upstream == first:
                forward += 1
                status = "forward"
            else:
                reversed_ += 1
                status = "REVERSED"
            part_rows.append({
                "part": part_index, "status": status, "first": first,
                "last": last, "upstream": upstream, "downstream": downstream,
                "source": source,
            })
        results.append({"oid": oid, "facilityid": fid, "parts": part_rows})

    print(f"Mains         : {len(mains)} features ({mains_fc})")
    print(f"Digitizing    : {forward} forward, {reversed_} REVERSED, "
          f"{unknown} undeterminable, {short} part(s) with <2 manholes")
    print(f"Flow sources  : network distance for connected pairs, "
          f"invert-in for NC pairs")

    if conflicts:
        print(f"\nInvert vs network disagreements on checked pairs: {len(conflicts)}")
        for a, b, ia, ib, main_oid in conflicts:
            print(f"  main OID {main_oid}: {name_of[a]} (inv {ia:.2f}) / "
                  f"{name_of[b]} (inv {ib:.2f}) — known 0.36 ft exception "
                  f"if this is MH-098/MH-096, otherwise investigate")

    bad = [r for r in results if any(p["status"] == "REVERSED" for p in r["parts"])]
    if bad:
        print(f"\nREVERSED mains (digitized end -> start against flow):")
        header = (f"{'OID':>5} {'FACILITYID':<12} {'start-side MH':<14} "
                  f"{'end-side MH':<14} {'flow':<25} {'source':<8}")
        print(header)
        print("-" * len(header))
        for r in bad:
            for p in r["parts"]:
                if p["status"] != "REVERSED":
                    continue
                up, down = p["upstream"], p["downstream"]
                flow = f"{name_of[up]} -> {name_of[down]}"
                print(
                    f"{r['oid']:>5} {r['facilityid'] or '':<12} "
                    f"{name_of[p['first']]:<14} {name_of[p['last']]:<14} "
                    f"{flow:<25} {p['source']:<8}"
                )

    undet = [r for r in results if any(p["status"] == "undeterminable" for p in r["parts"])]
    if undet:
        print(f"\nUndeterminable mains (no ordered manhole pair): "
              + ", ".join(f"OID {r['oid']}" for r in undet))

    if args.report:
        import csv
        with open(args.report, "w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                ["MainOID", "FACILITYID", "Part", "Status",
                 "StartSideMH", "EndSideMH", "UpstreamMH", "DownstreamMH", "FlowSource"]
            )
            for r in results:
                for p in r["parts"]:
                    writer.writerow([
                        r["oid"], r["facilityid"] or "", p["part"], p["status"],
                        name_of.get(p["first"], "") if p.get("first") else "",
                        name_of.get(p["last"], "") if p.get("last") else "",
                        name_of.get(p.get("upstream"), "") if p.get("upstream") else "",
                        name_of.get(p.get("downstream"), "") if p.get("downstream") else "",
                        p.get("source", ""),
                    ])
        print(f"\nWrote report: {args.report}")

    print()
    print("Summary")
    print(f"  mains            : {len(mains)}")
    print(f"  forward          : {forward}")
    print(f"  reversed         : {reversed_}")
    print(f"  undeterminable   : {unknown}")
    print(f"  parts <2 MH      : {short}")
    return 1 if reversed_ else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - last-resort clean exit
        sys.exit(nm.report_error(exc))
