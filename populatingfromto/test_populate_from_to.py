#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Offline unit checks for the pure-Python logic in ``populate_from_to.py``.

Runs with any Python 3 — ArcGIS Pro is not required.  ``populate_from_to``
imports ``arcpy`` at module level but none of the tested functions call into
it, so when ``arcpy`` is not installed a stub module is injected first (never
as a file beside the scripts: an ``arcpy.py`` there would shadow the real one
when the tool runs inside ArcGIS Pro).

    python test_populate_from_to.py

Exits 0 when every check passes, 1 otherwise.
"""

from __future__ import annotations

import math
import os
import random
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

import populate_from_to as pf


def check(label: str, ok: bool) -> bool:
    print(("PASS" if ok else "FAIL"), label)
    return ok


def manhole(oid: int, name: str, x: float, y: float) -> pf.Manhole:
    return pf.Manhole(oid=oid, name=name, x=x, y=y)


def main_with(
    parts: list[list[tuple[float, float]]],
    existing_from: object = None,
    existing_to: object = None,
    oid: int = 1,
) -> pf.Main:
    return pf.Main(
        oid=oid,
        facilityid=None,
        existing_from=existing_from,
        existing_to=existing_to,
        parts=parts,
    )


def main() -> int:
    results: list[bool] = []

    # --- (c) field hygiene: what counts as blank -------------------------
    results.append(check(
        "blank forms None/empty/whitespace are blank",
        all(pf.is_blank(v) for v in (None, "", " ", " \t\n")),
    ))
    results.append(check(
        "a real name is never blank",
        not pf.is_blank("MH-007") and not pf.is_blank(" MH-007 "),
    ))

    # An existing name equal to the computed one must never be rewritten.
    mh = [manhole(1, "MH-007", 0.0, 0.0), manhole(2, "MH-008", 10.0, 0.0)]
    results_, writes = pf.plan_mains(
        [main_with([[(0.0, 0.0), (10.0, 0.0)]],
                   existing_from="MH-007", existing_to="MH-008")],
        mh,
    )
    results.append(check(
        "matching existing values are never rewritten",
        writes == [] and results_[0].from_status == pf.STATUS_MATCHES
        and results_[0].to_status == pf.STATUS_MATCHES,
    ))

    # Whitespace-only existing values are writable.
    _, writes = pf.plan_mains(
        [main_with([[(0.0, 0.0), (10.0, 0.0)]],
                   existing_from=" ", existing_to=None)],
        mh,
    )
    results.append(check(
        "whitespace/null existing values are writable",
        {(w.oid, w.slot, w.name) for w in writes}
        == {(1, "from", "MH-007"), (1, "to", "MH-008")},
    ))

    # --- (b) keying epsilon ---------------------------------------------
    base = manhole(1, "MH-001", 1000.0, 2000.0)
    index = pf.build_manhole_index([base])
    results.append(check(
        "endpoint 1e-9 ft off still resolves",
        pf.resolve_end(1000.0 + 1e-9, 2000.0, index, pf.build_manhole_tree([base])).name == "MH-001",
    ))
    # The 6-decimal key is the float-noise epsilon.  A 5e-7 ft offset (the
    # order of the observed residual to the rounded key) resolves whenever
    # both positions round to the same 6-decimal bucket.
    near_key = manhole(1, "MH-001", 1000.0000006, 2000.0)
    near_key_index = pf.build_manhole_index([near_key])
    results.append(check(
        "5e-7 ft off still resolves inside the same key",
        pf.resolve_end(
            1000.0000011, 2000.0, near_key_index, pf.build_manhole_tree([near_key])
        ).name == "MH-001",
    ))
    # Manholes 3.157 ft apart: an endpoint between them is not snapped.
    near = [manhole(1, "MH-A", 0.0, 0.0), manhole(2, "MH-B", 3.157, 0.0)]
    near_index = pf.build_manhole_index(near)
    near_tree = pf.build_manhole_tree(near)
    results.append(check(
        "3.157 ft apart do not collide (each end resolves to itself)",
        pf.resolve_end(0.0, 0.0, near_index, near_tree).name == "MH-A"
        and pf.resolve_end(3.157, 0.0, near_index, near_tree).name == "MH-B",
    ))
    results.append(check(
        "a midpoint 1.58 ft from both is unmatched, not snapped",
        pf.resolve_end(1.5785, 0.0, near_index, near_tree).status == "unmatched",
    ))

    # --- (a) per-end partial write --------------------------------------
    # FROM is blank + matched -> written.  TO matches a manhole but already
    # holds a different name -> conflict only, never overwritten.
    mh2 = [manhole(1, "MH-001", 0.0, 0.0), manhole(2, "MH-002", 50.0, 0.0)]
    results_, writes = pf.plan_mains(
        [main_with([[(0.0, 0.0), (50.0, 0.0)]],
                   existing_from=None, existing_to="MH-999")],
        mh2,
    )
    results.append(check(
        "partial write fills the blank end only",
        writes == [pf.PlannedWrite(1, "from", "MH-001")],
    ))
    results.append(check(
        "the conflicting end is reported, not written",
        results_[0].from_status == pf.STATUS_WRITE
        and results_[0].to_status == pf.STATUS_CONFLICT
        and results_[0].main_status == "review",
    ))
    # A conflict on FROM must not block a blank TOMH.
    results_, writes = pf.plan_mains(
        [main_with([[(0.0, 0.0), (50.0, 0.0)]],
                   existing_from="MH-999", existing_to=None)],
        mh2,
    )
    results.append(check(
        "FROM conflict does not block writing blank TOMH",
        writes == [pf.PlannedWrite(1, "to", "MH-002")],
    ))

    # A non-blank value with no manhole at the key is "unsupported".
    results_, writes = pf.plan_mains(
        [main_with([[(0.0, 0.0), (900.0, 900.0)]],
                   existing_from=None, existing_to="MH-777")],
        mh2,
    )
    results.append(check(
        "unsupported existing value is reported and not written",
        writes == [pf.PlannedWrite(1, "from", "MH-001")]
        and results_[0].to_status == pf.STATUS_UNSUPPORTED,
    ))

    # One dangling end still fills the good end.
    results_, writes = pf.plan_mains(
        [main_with([[(0.0, 0.0), (900.0, 900.0)]], oid=7)],
        mh2,
    )
    results.append(check(
        "one dangling end still fills the good end",
        writes == [pf.PlannedWrite(7, "from", "MH-001")]
        and results_[0].main_status == "partial",
    ))

    # --- (d) endpoint selection and loops -------------------------------
    # A one-vertex stub first part must supply FROM; dropping it would move
    # FROM to the second part's start.
    parts = [[(7.0, 7.0)], [(0.0, 0.0), (9.0, 9.0)]]
    coords = pf.endpoint_coords(parts)
    results.append(check(
        "1-vertex first part keeps the FROM end",
        coords == ((7.0, 7.0), (9.0, 9.0)),
    ))
    stub_mh = [manhole(1, "MH-STUB", 7.0, 7.0), manhole(2, "MH-END", 9.0, 9.0)]
    results_, writes = pf.plan_mains([main_with(parts)], stub_mh)
    results.append(check(
        "1-vertex stub part does not shift which end is FROM",
        results_[0].computed_from == "MH-STUB"
        and results_[0].computed_to == "MH-END",
    ))
    results.append(check(
        "a degenerate part is flagged for the report",
        results_[0].degenerate is True,
    ))

    # A loop landing on one manhole writes both fields and is flagged.
    loop_mh = [manhole(1, "MH-001", 0.0, 0.0)]
    results_, writes = pf.plan_mains(
        [main_with([[(0.0, 0.0), (10.0, 0.0), (0.0, 0.0)]])], loop_mh
    )
    results.append(check(
        "loop writes the same name to both ends",
        {(w.slot, w.name) for w in writes}
        == {("from", "MH-001"), ("to", "MH-001")},
    ))
    results.append(check(
        "loop is flagged same-both-ends, not fatal",
        results_[0].main_status == "same-both-ends",
    ))

    # Stacked manholes at one key are ambiguous and never written.
    stacked = [manhole(1, "MH-A", 0.0, 0.0), manhole(2, "MH-B", 0.0, 0.0)]
    results_, writes = pf.plan_mains(
        [main_with([[(0.0, 0.0), (900.0, 900.0)]])], stacked
    )
    results.append(check(
        "stacked manholes are ambiguous and left blank",
        writes == [] and results_[0].from_status == pf.STATUS_AMBIGUOUS,
    ))

    # Null/degenerate endpoint geometry is reported, never written.
    results_, writes = pf.plan_mains([main_with([[]])], loop_mh)
    results.append(check(
        "a main with no usable vertex is reported, not written",
        writes == [] and results_[0].degenerate is True,
    ))

    # --- nearest-manhole reporting --------------------------------------
    name, distance = pf.tree_nearest(near_tree, 0.0, 4.0)
    results.append(check(
        "nearest manhole and distance are reported",
        name == "MH-A" and abs(distance - 4.0) < 1e-9,
    ))

    # --- k-d tree nearest lookup ----------------------------------------
    results.append(check(
        "an empty tree returns no nearest manhole",
        pf.tree_nearest(None, 0.0, 0.0) == (None, None),
    ))
    unnamed = [manhole(1, "", 0.0, 0.0), manhole(2, "MH-FAR", 10.0, 0.0)]
    name, distance = pf.tree_nearest(pf.build_manhole_tree(unnamed), 0.5, 0.0)
    results.append(check(
        "an unnamed nearest manhole reports distance but no name",
        name is None and abs(distance - 0.5) < 1e-9,
    ))

    # The tree must agree with a brute-force scan on a random cloud.
    random.seed(20261210)
    cloud = [
        manhole(i, f"MH-{i}", random.uniform(-100.0, 100.0),
                random.uniform(-100.0, 100.0))
        for i in range(200)
    ]
    cloud_tree = pf.build_manhole_tree(cloud)
    agree = True
    for _ in range(50):
        qx = random.uniform(-150.0, 150.0)
        qy = random.uniform(-150.0, 150.0)
        _, got = pf.tree_nearest(cloud_tree, qx, qy)
        want = min(math.hypot(qx - m.x, qy - m.y) for m in cloud)
        if got is None or abs(got - want) > 1e-9:
            agree = False
            break
    results.append(check(
        "k-d tree nearest distance matches a brute-force scan",
        agree,
    ))

    # --- (e) existing-field state accounting -----------------------------
    # An ambiguous end must not be counted as "blank": one of these two
    # loop ends already holds a value.
    stacked_mh = [manhole(1, "MH-A", 0.0, 0.0), manhole(2, "MH-B", 0.0, 0.0)]
    results_, _ = pf.plan_mains(
        [main_with(
            [[(0.0, 0.0), (5.0, 0.0), (0.0, 0.0)]],
            existing_from="MH-X", existing_to=None,
        )],
        stacked_mh,
    )
    blank, matches, conflict, unsupported, ambiguous = pf.existing_state_counts(results_)
    results.append(check(
        "ambiguous ends are not lumped into the blank count",
        blank == 0 and matches == 0 and conflict == 0
        and unsupported == 0 and ambiguous == 2,
    ))

    # --- (f) file-geodatabase root discovery -----------------------------
    def root_basename(path: str) -> str | None:
        root = pf._gdb_root(path)
        return os.path.basename(root) if root else None

    results.append(check(
        "gdb root is found from a nested class path",
        root_basename(os.path.join("scratch.gdb", "Water", "roads"))
        == "scratch.gdb",
    ))
    results.append(check(
        ".gdb matching is case-insensitive",
        root_basename(os.path.join("Scratch.GDB", "Water", "roads"))
        == "Scratch.GDB",
    ))
    results.append(check(
        "a path with no .gdb component has no gdb root",
        root_basename(os.path.join("data", "roads")) is None,
    ))

    print()
    print("all passed" if all(results) else "FAILURES PRESENT")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
