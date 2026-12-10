#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Offline checks for the pure-Python planning in ``populate_flowdir.py``.

    python test_populate_flowdir.py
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

import populate_flowdir as pf


def check(label: str, ok: bool) -> bool:
    print(("PASS" if ok else "FAIL"), label)
    return ok


def manhole(name: str, invert: object = 100.0, flowdir: object = None) -> pf.Manhole:
    return pf.Manhole(oid=1, name=name, flowdir=flowdir, invert=invert, x=0.0, y=0.0)


def main() -> int:
    results: list[bool] = []

    results.append(check("north", pf.compass(0) == "North"))
    results.append(check("east", pf.compass(90) == "East"))
    results.append(check("south", pf.compass(180) == "South"))
    results.append(check("west", pf.compass(270) == "West"))
    results.append(check("northeast", pf.compass(45) == "Northeast"))
    results.append(check("wraps past 360", pf.compass(359) == "North"))

    a = manhole("A", invert=100.0)
    lower = manhole("B", invert=99.0)
    higher = manhole("C", invert=101.0)
    unique = {m.name: m for m in (a, lower, higher)}

    plan = pf.plan_manhole(a, [], unique)
    results.append(check("no pipe is unavailable", plan.status == "unavailable"))

    plan = pf.plan_manhole(a, [pf.Edge("B", "South", 1)], unique)
    results.append(check("single pipe fills", plan.status == "write" and plan.candidate == "South"))

    plan = pf.plan_manhole(
        a,
        [pf.Edge("B", "South", 1), pf.Edge("C", "North", 2)],
        unique,
    )
    results.append(check("chooses downhill neighbour", plan.candidate == "South"))

    plan = pf.plan_manhole(
        a,
        [pf.Edge("B", "South", 1), pf.Edge("C", "East", 2)],
        {**unique, "C": manhole("C", invert=98.0)},
    )
    results.append(check("two downhill directions are ambiguous",
                         plan.status == "unavailable" and plan.note.startswith("ambiguous")))

    plan = pf.plan_manhole(
        a,
        [pf.Edge("B", "South", 1), pf.Edge("C", "North", 2)],
        {**unique,
         "B": manhole("B", invert=101.0),
         "C": manhole("C", invert=101.0)},
    )
    results.append(check("no lower neighbour is a sump",
                         plan.status == "unavailable" and plan.note.startswith("sump")))

    existing = manhole("A", invert=100.0, flowdir="South")
    plan = pf.plan_manhole(existing, [pf.Edge("B", "South", 1)], unique)
    results.append(check("existing match is preserved", plan.status == "matches"))

    existing = manhole("A", invert=100.0, flowdir="North")
    plan = pf.plan_manhole(existing, [pf.Edge("B", "South", 1)], unique)
    results.append(check("existing conflict is reported",
                         plan.status == "conflict" and plan.candidate == "South"))

    ok = all(results)
    print("\n" + ("all passed" if ok else "FAILURES"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
