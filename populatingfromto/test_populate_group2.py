#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Offline checks for the pure-Python planning in ``populate_group2.py``.

Uses the same in-memory ``arcpy`` stub as ``test_populate_from_to.py`` so no
ArcGIS Pro environment is required.

    python test_populate_group2.py
"""

from __future__ import annotations

import datetime as _dt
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

import populate_group2 as pg


def check(label: str, ok: bool) -> bool:
    print(("PASS" if ok else "FAIL"), label)
    return ok


def manhole(
    name: str,
    invert: object = 100.0,
    rim: object = 108.0,
    depth: object = 96.0,
    fix: object = None,
    gpsdate: object = None,
    oid: int = 1,
) -> pg.Manhole:
    return pg.Manhole(oid, name, invert, rim, depth, fix, gpsdate)


def main_with(
    existing_up: object = None,
    existing_down: object = None,
    existing_slope: object = None,
    existing_depth: object = None,
    length: object = 100.0,
) -> pg.Main:
    return pg.Main(
        oid=1,
        facilityid=1,
        from_name="A",
        to_name="B",
        length=length,
        existing_up=existing_up,
        existing_down=existing_down,
        existing_slope=existing_slope,
        existing_depth=existing_depth,
    )


def plan(main: pg.Main, from_mh: pg.Manhole, to_mh: pg.Manhole, **kwargs) -> pg.MainPlan:
    by_name = {from_mh.name: [from_mh], to_mh.name: [to_mh]}
    return pg.plan_main(
        main,
        by_name,
        kwargs.get("slope_units", "percent"),
        kwargs.get("slope_decimals", 2),
        kwargs.get("depth_decimals", 2),
    )


def main() -> int:
    results: list[bool] = []

    results.append(check("half-up rounding", pg.round_half_up(0.615, 2) == 0.62))
    results.append(check("median of two", pg.median([101.0, 152.0]) == 126.5))

    a = manhole("A", invert=100.0, depth=96.0)
    b = manhole("B", invert=99.0, depth=84.0, oid=2)
    filled = plan(main_with(), a, b)
    results.append(check("UPELEV is the from invert", filled.up.candidate == 100.0))
    results.append(check("DOWNELEV is the to invert", filled.down.candidate == 99.0))
    results.append(check("SLOPE is percent", filled.slope.candidate == 1.0))
    results.append(check("DEPTH is median/12 in feet", filled.depth.candidate == 7.5))
    results.append(check("all four planned", len(filled.writes) == 4))
    results.append(check("status filled", filled.status == "filled"))

    ratio = plan(main_with(), a, b, slope_units="ratio", slope_decimals=4)
    results.append(check("ratio mode stores ft/ft", ratio.slope.candidate == 0.01))

    reversal = plan(main_with(), manhole("A", invert=99.0), manhole("B", invert=100.0))
    results.append(check("reversal leaves SLOPE blank", reversal.slope.candidate is None))
    results.append(check("reversal still writes elevations", len(reversal.writes) == 3))
    results.append(check("reversal needs review", reversal.status == "review"))

    one_depth = plan(main_with(), a, manhole("B", depth=None))
    results.append(check("one endpoint depth is not used", one_depth.depth.candidate is None))
    results.append(check("missing depth is partial", one_depth.status == "partial"))

    conflict = plan(main_with(existing_up=123.0), a, b)
    results.append(check("existing value is not overwritten", conflict.up.status == "conflict"))
    results.append(check("conflict needs review", conflict.status == "review"))
    results.append(check("conflicting field is not written",
                        all(w[1] != "up" for w in conflict.writes)))

    mh_plan = pg.plan_manhole(
        manhole("A", fix=_dt.datetime(2026, 11, 24, 20, 37, 7), gpsdate=None)
    )
    results.append(check("GPSDATE is the fix date",
                         mh_plan.gpsdate.candidate == _dt.date(2026, 11, 24)))
    results.append(check("GPSDATE write planned", mh_plan.status == "filled"))
    results.append(check(
        "GPSDATE date matches midnight datetime",
        pg.values_equal(_dt.datetime(2026, 11, 24), _dt.date(2026, 11, 24)),
    ))

    ok = all(results)
    print("\n" + ("all passed" if ok else "FAILURES"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
