#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Fill the convention-derived sewer fields ("group 2") in a file geodatabase.

Populates, for blanks only:

* ``SewerGravityMains.UPELEV``   - ``INVERT1HIGHELEV`` at the FROMMH manhole
* ``SewerGravityMains.DOWNELEV`` - ``INVERT1HIGHELEV`` at the TOMH manhole
* ``SewerGravityMains.SLOPE``    - ``(UPELEV - DOWNELEV) / Shape_Length``,
  stored as a **percent to the nearest hundredth** (as-built convention)
* ``SewerGravityMains.DEPTH``    - median of the two endpoint manhole depths,
  converted from inches to **decimal feet**; both ends are required
* ``SewerManholes.GPSDATE``      - calendar date of ``ESRIGNSS_FIXDATETIME``

The main elevations use the digitizing direction exactly as stored in
FROMMH/TOMH - no flow correction.  A main whose from-invert is lower than
its to-invert is reported as ``reversal`` and its SLOPE is left blank.

Dry run by default.  ``--apply`` copies the file geodatabase first, then
writes the blanks inside one edit session.  Existing values are never
overwritten; disagreements are reported as ``conflict``.

Run with the ArcGIS Pro Python environment::

    "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\envs\\arcgispro-py3\\python.exe" ^
        populate_group2.py scratch.gdb\\SewerManholes ^
        --report group2_mains.csv --manhole-report group2_manholes.csv

Exit codes:
    0  ran clean (missing inputs and dangling ends are normal QA output)
    1  rows need a human decision (reversal, conflict, duplicate names)
    2  error (bad inputs/CRS, backup failed, workspace lock, ...)
"""

from __future__ import annotations

import argparse
import collections
import csv
import os
import shutil
import sys
from dataclasses import dataclass, field
from datetime import date, datetime as _DateTime
from decimal import Decimal, ROUND_HALF_UP

import arcpy

DEFAULT_NAME_FIELD = "SSMHNAME"
DEFAULT_FROM_FIELD = "FROMMH"
DEFAULT_TO_FIELD = "TOMH"
DEFAULT_UP_FIELD = "UPELEV"
DEFAULT_DOWN_FIELD = "DOWNELEV"
DEFAULT_SLOPE_FIELD = "SLOPE"
DEFAULT_MAIN_DEPTH_FIELD = "DEPTH"
DEFAULT_GPSDATE_FIELD = "GPSDATE"
DEFAULT_INVERT_FIELD = "INVERT1HIGHELEV"
DEFAULT_RIM_FIELD = "RIMELEV"
DEFAULT_MH_DEPTH_FIELD = "DEPTH"
DEFAULT_FIX_FIELD = "ESRIGNSS_FIXDATETIME"

INCHES_PER_FOOT = 12.0

LOCK_HINTS = (
    "lock",
    "already in use",
    "in use",
    "being used",
    "cannot access",
    "failed to open",
)


# ---------------------------------------------------------------------------
# Value helpers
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


def round_half_up(value: float, decimals: int) -> float:
    """Round like an as-built sheet (half away from zero), not banker's."""
    quantum = Decimal(1).scaleb(-decimals)
    return float(Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def values_equal(left: object, right: object) -> bool:
    if is_blank(left) and is_blank(right):
        return True
    left_number = number(left)
    right_number = number(right)
    if left_number is not None and right_number is not None:
        return abs(left_number - right_number) < 1e-9
    if isinstance(left, (date, _DateTime)) and isinstance(right, (date, _DateTime)):
        left_date = left.date() if isinstance(left, _DateTime) else left
        right_date = right.date() if isinstance(right, _DateTime) else right
        return left_date == right_date
    return str(left).strip() == str(right).strip()


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class Manhole:
    oid: int
    name: str
    invert: float | None
    rim: float | None
    depth: float | None
    fix: object
    gpsdate: object


@dataclass
class Main:
    oid: int
    facilityid: object
    from_name: str
    to_name: str
    length: float | None
    existing_up: object
    existing_down: object
    existing_slope: object
    existing_depth: object


@dataclass
class FieldPlan:
    existing: object
    candidate: object
    status: str  # write | matches | conflict | existing | unavailable


@dataclass
class MainPlan:
    oid: int
    facilityid: object
    from_name: str
    to_name: str
    up: FieldPlan
    down: FieldPlan
    slope: FieldPlan
    depth: FieldPlan
    status: str
    notes: list[str] = field(default_factory=list)

    @property
    def review(self) -> bool:
        return self.status == "review"

    @property
    def writes(self) -> list[tuple[int, str, object]]:
        plans = (
            ("up", self.up),
            ("down", self.down),
            ("slope", self.slope),
            ("depth", self.depth),
        )
        return [
            (self.oid, slot, plan.candidate)
            for slot, plan in plans
            if plan.status == "write"
        ]


@dataclass
class ManholePlan:
    oid: int
    name: str
    gpsdate: FieldPlan
    status: str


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
    fc: str,
    name_field: str,
    invert_field: str,
    rim_field: str,
    depth_field: str,
    fix_field: str,
    gpsdate_field: str,
) -> list[Manhole]:
    fields = [
        "OID@",
        resolve_field(field_info(fc), name_field, fc, "--name-field"),
        resolve_field(field_info(fc), invert_field, fc, "--invert-field"),
        resolve_field(field_info(fc), rim_field, fc, "--rim-field"),
        resolve_field(field_info(fc), depth_field, fc, "--manhole-depth-field"),
        resolve_field(field_info(fc), fix_field, fc, "--fix-field"),
        resolve_field(field_info(fc), gpsdate_field, fc, "--gpsdate-field"),
    ]
    manholes = []
    with arcpy.da.SearchCursor(fc, fields) as cursor:
        for oid, name, invert, rim, depth, fix, gpsdate in cursor:
            manholes.append(
                Manhole(
                    oid=oid,
                    name="" if name is None else str(name).strip(),
                    invert=number(invert),
                    rim=number(rim),
                    depth=number(depth),
                    fix=fix,
                    gpsdate=gpsdate,
                )
            )
    return manholes


def read_mains(
    fc: str,
    from_field: str,
    to_field: str,
    up_field: str,
    down_field: str,
    slope_field: str,
    depth_field: str,
) -> list[Main]:
    info = field_info(fc)
    canonical = {
        "from": resolve_field(info, from_field, fc, "--from-field"),
        "to": resolve_field(info, to_field, fc, "--to-field"),
        "up": resolve_field(info, up_field, fc, "--up-field"),
        "down": resolve_field(info, down_field, fc, "--down-field"),
        "slope": resolve_field(info, slope_field, fc, "--slope-field"),
        "depth": resolve_field(info, depth_field, fc, "--depth-field"),
    }
    facility = info.get("facilityid")
    fields = ["OID@"]
    if facility is not None:
        fields.append(facility.name)
    fields.extend(
        [
            canonical["from"],
            canonical["to"],
            canonical["up"],
            canonical["down"],
            canonical["slope"],
            canonical["depth"],
            "SHAPE@LENGTH",
        ]
    )
    mains = []
    with arcpy.da.SearchCursor(fc, fields) as cursor:
        for row in cursor:
            position = 1
            facilityid = None
            if facility is not None:
                facilityid = row[position]
                position += 1
            from_name, to_name = row[position], row[position + 1]
            up, down, slope, depth = row[position + 2:position + 6]
            length = number(row[position + 6])
            mains.append(
                Main(
                    oid=row[0],
                    facilityid=facilityid,
                    from_name="" if from_name is None else str(from_name).strip(),
                    to_name="" if to_name is None else str(to_name).strip(),
                    length=length if length and length > 0 else None,
                    existing_up=up,
                    existing_down=down,
                    existing_slope=slope,
                    existing_depth=depth,
                )
            )
    return mains


# ---------------------------------------------------------------------------
# Planning (pure)
# ---------------------------------------------------------------------------


def field_plan(existing: object, candidate: object) -> FieldPlan:
    if candidate is None:
        return FieldPlan(existing, None, "unavailable" if is_blank(existing) else "existing")
    if is_blank(existing):
        return FieldPlan(existing, candidate, "write")
    if values_equal(existing, candidate):
        return FieldPlan(existing, candidate, "matches")
    return FieldPlan(existing, candidate, "conflict")


def usable_invert(manhole: Manhole) -> float | None:
    """An invert that is present and not obviously above the rim."""
    if manhole.invert is None:
        return None
    if manhole.rim is not None:
        # Reject an invert above the rim; a 250 ft manhole is not real here.
        if manhole.invert > manhole.rim + 0.01 or manhole.rim - manhole.invert > 250:
            return None
    return manhole.invert


def plan_main(
    main: Main,
    by_name: dict[str, list[Manhole]],
    slope_units: str,
    slope_decimals: int,
    depth_decimals: int,
) -> MainPlan:
    notes: list[str] = []
    from_hits = by_name.get(main.from_name, [])
    to_hits = by_name.get(main.to_name, [])

    from_mh = from_hits[0] if len(from_hits) == 1 else None
    to_mh = to_hits[0] if len(to_hits) == 1 else None
    if not main.from_name:
        notes.append("FROMMH is blank")
    elif not from_hits:
        notes.append(f"FROMMH {main.from_name!r} not found")
    elif len(from_hits) > 1:
        notes.append(f"FROMMH {main.from_name!r} is not unique")
    if not main.to_name:
        notes.append("TOMH is blank")
    elif not to_hits:
        notes.append(f"TOMH {main.to_name!r} not found")
    elif len(to_hits) > 1:
        notes.append(f"TOMH {main.to_name!r} is not unique")

    up_candidate = usable_invert(from_mh) if from_mh is not None else None
    down_candidate = usable_invert(to_mh) if to_mh is not None else None
    if from_mh is not None and up_candidate is None:
        notes.append("FROMMH has no usable invert")
    if to_mh is not None and down_candidate is None:
        notes.append("TOMH has no usable invert")

    slope_candidate = None
    reversal = False
    if up_candidate is not None and down_candidate is not None and main.length:
        ratio = (up_candidate - down_candidate) / main.length
        if ratio < 0:
            reversal = True
            notes.append("invert rise in digitizing direction; slope left blank")
        else:
            percent = ratio * 100.0 if slope_units == "percent" else ratio
            slope_candidate = round_half_up(percent, slope_decimals)

    depth_candidate = None
    depth_note = None
    depths = []
    if from_mh is not None and from_mh.depth is not None:
        depths.append(from_mh.depth)
    if to_mh is not None and to_mh.depth is not None:
        depths.append(to_mh.depth)
    if len(depths) == 2:
        depth_candidate = round_half_up(median(depths) / INCHES_PER_FOOT, depth_decimals)
    elif depths:
        depth_note = "only one endpoint has a depth"
    else:
        depth_note = "no endpoint depth"
    if depth_note:
        notes.append(depth_note)

    up = field_plan(main.existing_up, up_candidate)
    down = field_plan(main.existing_down, down_candidate)
    slope = field_plan(main.existing_slope, slope_candidate)
    depth = field_plan(main.existing_depth, depth_candidate)

    plans = (up, down, slope, depth)
    if reversal or any(plan.status == "conflict" for plan in plans):
        status = "review"
    elif any(plan.status == "write" for plan in plans):
        missing = any(plan.status == "unavailable" for plan in plans)
        status = "partial" if missing else "filled"
    elif any(plan.status == "unavailable" for plan in plans):
        status = "unavailable"
    else:
        status = "existing"

    return MainPlan(
        oid=main.oid,
        facilityid=main.facilityid,
        from_name=main.from_name,
        to_name=main.to_name,
        up=up,
        down=down,
        slope=slope,
        depth=depth,
        status=status,
        notes=notes,
    )


def plan_manhole(manhole: Manhole) -> ManholePlan:
    candidate = None
    if isinstance(manhole.fix, _DateTime):
        candidate = manhole.fix.date()
    elif isinstance(manhole.fix, date):
        candidate = manhole.fix
    plan = field_plan(manhole.gpsdate, candidate)
    if plan.status == "conflict":
        status = "review"
    elif plan.status == "write":
        status = "filled"
    elif plan.status == "matches":
        status = "existing"
    else:
        status = "unavailable"
    return ManholePlan(manhole.oid, manhole.name, plan, status)


def duplicate_names(manholes: list[Manhole]) -> list[str]:
    counts = collections.Counter(m.name for m in manholes if m.name)
    return sorted(name for name, count in counts.items() if count > 1)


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


def apply_updates(
    fc: str,
    field_names: dict[str, str],
    targets: dict[int, dict[str, object]],
    editor: "arcpy.da.Editor",
) -> tuple[int, int, int]:
    """Update blanks inside an already-open edit session."""
    written = 0
    rows = 0
    skipped = 0
    slots = list(field_names)
    fields = ["OID@"] + [field_names[slot] for slot in slots]
    with arcpy.da.UpdateCursor(fc, fields) as cursor:
        for row in cursor:
            wanted = targets.get(row[0])
            if not wanted:
                continue
            changed = False
            for index, slot in enumerate(slots, start=1):
                if slot not in wanted:
                    continue
                if is_blank(row[index]):
                    row[index] = wanted[slot]
                    written += 1
                    changed = True
                else:
                    skipped += 1
            if changed:
                cursor.updateRow(row)
                rows += 1
    return written, rows, skipped


def apply_all(
    mains_fc: str,
    main_fields: dict[str, str],
    main_targets: dict[int, dict[str, object]],
    manholes_fc: str,
    manhole_fields: dict[str, str],
    manhole_targets: dict[int, dict[str, object]],
) -> tuple[int, int, int]:
    """Write both feature classes in one edit session when they share a gdb."""
    main_workspace = _gdb_root(arcpy.Describe(mains_fc).path) or arcpy.Describe(mains_fc).path
    manhole_workspace = (
        _gdb_root(arcpy.Describe(manholes_fc).path) or arcpy.Describe(manholes_fc).path
    )
    written = rows = skipped = 0

    if main_workspace == manhole_workspace:
        workspace = main_workspace
        editor = arcpy.da.Editor(workspace)
        editor.startEditing(False, False)
        operation_started = False
        saved = False
        try:
            editor.startOperation()
            operation_started = True
            w, r, s = apply_updates(mains_fc, main_fields, main_targets, editor)
            written += w
            rows += r
            skipped += s
            w, r, s = apply_updates(manholes_fc, manhole_fields, manhole_targets, editor)
            written += w
            rows += r
            skipped += s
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
        return written, rows, skipped

    # Different workspaces: separate sessions.  Backups were already made.
    for fc, fields, targets in (
        (mains_fc, main_fields, main_targets),
        (manholes_fc, manhole_fields, manhole_targets),
    ):
        workspace = _gdb_root(arcpy.Describe(fc).path) or arcpy.Describe(fc).path
        editor = arcpy.da.Editor(workspace)
        editor.startEditing(False, False)
        operation_started = False
        saved = False
        try:
            editor.startOperation()
            operation_started = True
            w, r, s = apply_updates(fc, fields, targets, editor)
            written += w
            rows += r
            skipped += s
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
    return written, rows, skipped


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def text(value: object) -> str:
    if is_blank(value):
        return ""
    if isinstance(value, (date, _DateTime)):
        return value.strftime("%Y-%m-%d")
    return str(value)


def fmt_number(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.10g}"
    return text(value)


def write_main_report(path: str, plans: list[MainPlan]) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "OID",
                "FACILITYID",
                "FROMMH",
                "TOMH",
                "UPELEV_Existing",
                "UPELEV_New",
                "DOWNELEV_Existing",
                "DOWNELEV_New",
                "SLOPE_Existing",
                "SLOPE_New",
                "DEPTH_Existing",
                "DEPTH_New",
                "UPELEV_Status",
                "DOWNELEV_Status",
                "SLOPE_Status",
                "DEPTH_Status",
                "MainStatus",
                "Notes",
            ]
        )
        for plan in plans:
            writer.writerow(
                [
                    plan.oid,
                    text(plan.facilityid),
                    plan.from_name,
                    plan.to_name,
                    fmt_number(plan.up.existing),
                    fmt_number(plan.up.candidate),
                    fmt_number(plan.down.existing),
                    fmt_number(plan.down.candidate),
                    fmt_number(plan.slope.existing),
                    fmt_number(plan.slope.candidate),
                    fmt_number(plan.depth.existing),
                    fmt_number(plan.depth.candidate),
                    plan.up.status,
                    plan.down.status,
                    plan.slope.status,
                    plan.depth.status,
                    plan.status,
                    "; ".join(plan.notes),
                ]
            )
    print(f"Wrote report: {path}")


def write_manhole_report(path: str, plans: list[ManholePlan]) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["OID", "SSMHNAME", "GPSDATE_Existing", "GPSDATE_New", "Status"]
        )
        for plan in plans:
            writer.writerow(
                [
                    plan.oid,
                    plan.name,
                    text(plan.gpsdate.existing),
                    text(plan.gpsdate.candidate),
                    plan.status,
                ]
            )
    print(f"Wrote report: {path}")


def count_status(plans, attr: str) -> dict[str, int]:
    counts = collections.Counter()
    for plan in plans:
        if attr == "status":
            counts[plan.status] += 1
        else:
            counts[getattr(plan, attr).status] += 1
    return dict(counts)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Fill convention-derived fields (UPELEV, DOWNELEV, SLOPE, main "
            "DEPTH, manhole GPSDATE). Blanks only; dry run unless --apply."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("feature_class", help="Path to the manhole point feature class")
    parser.add_argument("--mains", metavar="FEATURE_CLASS",
                        help="Main line feature class; auto-detected if omitted")
    parser.add_argument("--name-field", default=DEFAULT_NAME_FIELD)
    parser.add_argument("--from-field", default=DEFAULT_FROM_FIELD)
    parser.add_argument("--to-field", default=DEFAULT_TO_FIELD)
    parser.add_argument("--up-field", default=DEFAULT_UP_FIELD)
    parser.add_argument("--down-field", default=DEFAULT_DOWN_FIELD)
    parser.add_argument("--slope-field", default=DEFAULT_SLOPE_FIELD)
    parser.add_argument("--depth-field", default=DEFAULT_MAIN_DEPTH_FIELD)
    parser.add_argument("--gpsdate-field", default=DEFAULT_GPSDATE_FIELD)
    parser.add_argument("--invert-field", default=DEFAULT_INVERT_FIELD)
    parser.add_argument("--rim-field", default=DEFAULT_RIM_FIELD)
    parser.add_argument("--manhole-depth-field", default=DEFAULT_MH_DEPTH_FIELD)
    parser.add_argument("--fix-field", default=DEFAULT_FIX_FIELD)
    parser.add_argument(
        "--slope-units",
        choices=("percent", "ratio"),
        default="percent",
        help="SLOPE storage: percent (as-built) or raw ft/ft ratio",
    )
    parser.add_argument(
        "--slope-decimals", type=int, default=2,
        help="Decimal places for SLOPE",
    )
    parser.add_argument(
        "--depth-decimals", type=int, default=2,
        help="Decimal places for main DEPTH in feet",
    )
    parser.add_argument("--report", metavar="CSV", help="Write the main report")
    parser.add_argument("--manhole-report", metavar="CSV",
                        help="Write the manhole GPSDATE report")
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
            args.feature_class,
            args.name_field,
            args.invert_field,
            args.rim_field,
            args.manhole_depth_field,
            args.fix_field,
            args.gpsdate_field,
        )
        mains = read_mains(
            mains_fc,
            args.from_field,
            args.to_field,
            args.up_field,
            args.down_field,
            args.slope_field,
            args.depth_field,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    units = describe_units(mains_fc)
    if units[1] and "foot" not in units[1].lower() and "feet" not in units[1].lower():
        print(
            f"warning: linear unit is {units[1]!r}; UPELEV/DOWNELEV and SLOPE "
            "assume elevations and length in feet.",
            file=sys.stderr,
        )

    for name in duplicate_names(manholes):
        print(f"warning: name {name!r} appears on more than one manhole.",
              file=sys.stderr)

    by_name: dict[str, list[Manhole]] = collections.defaultdict(list)
    for manhole in manholes:
        if manhole.name:
            by_name[manhole.name].append(manhole)

    main_plans = [
        plan_main(main, by_name, args.slope_units, args.slope_decimals,
                  args.depth_decimals)
        for main in mains
    ]
    manhole_plans = [plan_manhole(m) for m in manholes]

    main_targets = collections.defaultdict(dict)
    for plan in main_plans:
        for oid, slot, value in plan.writes:
            main_targets[oid][slot] = value
    manhole_targets = {
        plan.oid: {"gpsdate": plan.gpsdate.candidate}
        for plan in manhole_plans
        if plan.gpsdate.status == "write"
    }

    review = sum(1 for p in main_plans if p.review)
    review += sum(1 for p in manhole_plans if p.status == "review")

    print("Group 2 derivation")
    print(f"  manholes  : {len(manholes)}")
    print(f"  mains     : {len(mains)}")
    for label, attr in (
        ("UPELEV", "up"),
        ("DOWNELEV", "down"),
        ("SLOPE", "slope"),
        ("DEPTH", "depth"),
    ):
        counts = count_status(main_plans, attr)
        print(
            "  %-9s : %s"
            % (label, ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
        )
    gps_counts = count_status(manhole_plans, "gpsdate")
    print(
        "  GPSDATE   : %s"
        % ", ".join(f"{k}={v}" for k, v in sorted(gps_counts.items()))
    )
    print("  main status: %s"
          % ", ".join(f"{k}={v}" for k, v in sorted(count_status(main_plans, "status").items())))
    if review:
        print(f"  review    : {review} row(s) need a human decision")
        for plan in main_plans:
            if plan.review:
                print(f"    main OID {plan.oid}: {', '.join(plan.notes) or 'conflict'}")

    if args.report:
        try:
            write_main_report(args.report, main_plans)
        except OSError as exc:
            print(f"warning: could not write report: {exc}", file=sys.stderr)
    if args.manhole_report:
        try:
            write_manhole_report(args.manhole_report, manhole_plans)
        except OSError as exc:
            print(f"warning: could not write report: {exc}", file=sys.stderr)

    main_fields = {
        "up": resolve_field(field_info(mains_fc), args.up_field, mains_fc, "--up-field"),
        "down": resolve_field(field_info(mains_fc), args.down_field, mains_fc, "--down-field"),
        "slope": resolve_field(field_info(mains_fc), args.slope_field, mains_fc, "--slope-field"),
        "depth": resolve_field(field_info(mains_fc), args.depth_field, mains_fc, "--depth-field"),
    }
    manhole_fields = {
        "gpsdate": resolve_field(field_info(args.feature_class), args.gpsdate_field,
                                 args.feature_class, "--gpsdate-field")
    }

    written = rows = skipped = 0
    if args.apply:
        print()
        if not args.no_backup:
            backed_up: set[str] = set()
            for fc in (mains_fc, args.feature_class):
                root = _gdb_root(arcpy.Describe(fc).path)
                if root is None or root in backed_up:
                    continue
                backed_up.add(root)
                try:
                    destination = backup_geodatabase(fc)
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
        written, rows, skipped = apply_all(
            mains_fc,
            main_fields,
            dict(main_targets),
            args.feature_class,
            manhole_fields,
            manhole_targets,
        )
        print(
            f"Applied: {written} field(s) written across {rows} row(s)."
        )
        if skipped:
            print(
                f"         {skipped} field(s) changed after the read phase and "
                "were left untouched."
            )
    else:
        planned = sum(len(writes) for writes in main_targets.values())
        planned += len(manhole_targets)
        print()
        print(f"Dry run: no changes written. {planned} blank(s) would be filled.")
        print("Re-run with --apply to write them.")

    return 1 if review else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - last-resort clean exit
        sys.exit(report_error(exc))
