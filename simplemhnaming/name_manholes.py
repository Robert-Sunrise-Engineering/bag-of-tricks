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
    fc: str, field: str, assignments: list[Assignment]
) -> tuple[int, int]:
    """Write proposed names where the current value is still missing.

    Returns ``(written, skipped)``.  A row is skipped if it already has a
    non-blank name by the time the update runs, so a re-run cannot duplicate
    names or overwrite work done in the meantime.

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
                if is_missing(current):
                    row[1] = proposed_by_oid[oid]
                    cursor.updateRow(row)
                    written += 1
                else:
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
) -> None:
    """Write a small labeled SVG scatter so numbering can be eyeballed."""
    if not points:
        print("warning: no points to draw; skipping HTML preview.", file=sys.stderr)
        return

    xs = [p.x for p in points]
    ys = [p.y for p in points]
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
</ul>
<div class="grid">
{chr(10).join(parts)}
</div>
<table>
  <tr><td class="label">Examined</td><td>{len(points)}</td></tr>
  <tr><td class="label">Missing</td><td>{missing_count}</td></tr>
  <tr><td class="label">Already named</td><td>{already_count}</td></tr>
  <tr><td class="label">Rows</td><td>{row_count}</td></tr>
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
        choices=("rows", "east"),
        default="rows",
        help=(
            "rows: north-to-south bands, west-to-east inside a band. "
            "east: each pass starts at the northernmost remaining manhole "
            "and steps to its nearest unvisited manhole to the east"
        ),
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

    used = existing_numbers(points, args.prefix)
    if args.order == "east":
        ordered = order_east(missing)
    else:
        ordered = order_missing(missing, args.row_height)
    assignments = build_assignments(ordered, used, args.prefix, args.digits)

    row_numbers = {row for _, row in ordered}
    pass_word = "Passes" if args.order == "east" else "Rows"

    print(f"Feature class : {args.feature_class}")
    print(f"Field         : {args.field}")
    print(f"Spatial ref   : {sr_name}")
    print(f"Linear unit   : {unit_name} (used by --row-height)")
    print(f"Order         : {args.order}")
    if args.order == "rows":
        print(f"Row height    : {args.row_height:g} {unit_name}")
    print(
        f"Points        : {len(points)} examined, {len(missing)} missing, "
        f"{len(already_named)} already named"
    )
    print(f"{pass_word:<13} : {len(row_numbers)}")
    print(f"Numbers in use: {sorted(used)}")

    if assignments:
        print()
        print(
            "Numbering proposal (dry run)"
            if not args.apply
            else "Numbering proposal"
        )
        group_word = "Pass" if args.order == "east" else "Row"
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
        if args.order == "east":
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
            )
        except OSError as exc:
            print(f"warning: could not write HTML preview: {exc}", file=sys.stderr)

    written = 0
    skipped = 0
    if args.apply:
        if not assignments:
            print()
            print("No missing names; nothing to apply. (Idempotent re-run.)")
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
                    args.feature_class, args.field, assignments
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
    print(f"  missing       : {len(missing)}")
    print(f"  already named : {len(already_named)}")
    print(f"  assigned      : {written if args.apply else len(assignments)}")
    print(f"  skipped       : {skipped}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
