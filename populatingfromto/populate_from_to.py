#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Populate FROMMH / TOMH on sewer gravity mains from manhole names.

The convention: ``FROMMH`` is the manhole name at the polyline's **first**
vertex and ``TOMH`` the name at its **last** vertex, exactly as drawn
(digitizing direction).  No invert/flow analysis and no geometry edits.

An endpoint is linked to a manhole only when it coincides exactly at a
6-decimal (about 1e-6 US survey foot) key.  That key is the float-noise
epsilon, not a snap radius: it cannot bridge the real multi-foot gaps where
a main genuinely dangles.  Unmatched ends are left null and reported.

Only blank fields are written; an existing value is never overwritten even
when geometry disagrees with it (the disagreement is reported instead).

The default is a dry run.  ``--apply`` fills the blanks and copies the file
geodatabase to ``<stem>_backup_<stamp>.gdb`` first.

Run with the ArcGIS Pro Python environment::

    "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\envs\\arcgispro-py3\\python.exe" ^
        populate_from_to.py scratch.gdb\\SewerManholes ^
        --report fromto_dry.csv

Exit codes:
    0  ran clean (dangling ends are normal QA output and never fail a run)
    1  rows need a human decision (conflict, ambiguous, unsupported value)
    2  error (bad inputs/CRS, backup failed, workspace lock, ...)

Several helpers are adapted from the sibling ``simplemhnaming`` trick
(``name_manholes.py`` / ``check_mains_direction.py``): ``describe_units``,
``backup_geodatabase``, ``report_error`` and ``LOCK_HINTS``,
``find_companion_mains``, the CSV/report style, and the ``arcpy.da.Editor``
write pattern.
"""

from __future__ import annotations

import argparse
import collections
import csv
import math
import os
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime as _DateTime

import arcpy

DEFAULT_NAME_FIELD = "SSMHNAME"
DEFAULT_FROM_FIELD = "FROMMH"
DEFAULT_TO_FIELD = "TOMH"

# Endpoints are bit-identical to no manhole, but the observed coincidence
# residual is at most ~6.4e-7 ft while the smallest real gap is ~3.16 ft.
# Six decimals is the float-noise epsilon that separates the two populations
# without ever acting as a snap radius.
MATCH_DECIMALS = 6

# Message fragments that mean the geodatabase is probably open elsewhere.
LOCK_HINTS = (
    "lock",
    "already in use",
    "in use",
    "being used",
    "cannot access",
    "failed to open",
)

# Per-end statuses (the combined match + existing-value outcome).
STATUS_WRITE = "write"              # blank existing, one manhole matched
STATUS_MATCHES = "matches"          # existing already equals the matched name
STATUS_CONFLICT = "conflict"        # existing differs from the matched name
STATUS_UNMATCHED = "unmatched"      # blank existing, no manhole at the key
STATUS_UNSUPPORTED = "unsupported"  # non-blank existing, no manhole at the key
STATUS_AMBIGUOUS = "ambiguous"      # stacked manholes at the key

REVIEW_STATUSES = frozenset(
    {STATUS_CONFLICT, STATUS_AMBIGUOUS, STATUS_UNSUPPORTED}
)
MATCHED_STATUSES = frozenset({STATUS_WRITE, STATUS_MATCHES, STATUS_CONFLICT})


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Manhole:
    """One manhole point, with its name normalised to a stripped string."""

    oid: int
    name: str
    x: float
    y: float


@dataclass
class _KDNode:
    """A node in the 2-D k-d tree used for nearest-manhole lookups."""

    manhole: Manhole
    axis: int  # 0 splits on x, 1 splits on y
    left: _KDNode | None
    right: _KDNode | None


@dataclass
class Main:
    """One gravity main, with raw parts kept in storage order."""

    oid: int
    facilityid: object
    existing_from: object
    existing_to: object
    parts: list[list[tuple[float, float]]]


@dataclass(frozen=True)
class EndResolution:
    """What the geometry says about one main endpoint."""

    status: str  # "matched" | "unmatched" | "ambiguous"
    name: str | None
    nearest: str | None
    distance: float | None


@dataclass(frozen=True)
class PlannedWrite:
    """A blank field to fill: ``slot`` is ``"from"`` or ``"to"``."""

    oid: int
    slot: str
    name: str


@dataclass
class MainResult:
    """The per-main outcome used by the stdout report and the CSV."""

    oid: int
    facilityid: object
    existing_from: object
    existing_to: object
    computed_from: str | None
    computed_to: str | None
    from_status: str
    to_status: str
    main_status: str
    start_nearest: str | None
    start_dist: float | None
    end_nearest: str | None
    end_dist: float | None
    part_count: int
    degenerate: bool

    @property
    def multipart(self) -> bool:
        return self.part_count > 1


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def is_blank(value: object) -> bool:
    """True when a field value counts as empty (null or whitespace only)."""
    if value is None:
        return True
    return not str(value).strip()


def match_key(x: float, y: float) -> tuple[float, float]:
    """The 6-decimal coincidence key for an XY position."""
    return (round(x, MATCH_DECIMALS), round(y, MATCH_DECIMALS))


def _build_kd(points: list[Manhole], depth: int = 0) -> _KDNode | None:
    """Recursively build a balanced 2-D k-d tree over ``points``."""
    if not points:
        return None
    axis = depth % 2
    points.sort(key=lambda manhole: manhole.x if axis == 0 else manhole.y)
    mid = len(points) // 2
    return _KDNode(
        manhole=points[mid],
        axis=axis,
        left=_build_kd(points[:mid], depth + 1),
        right=_build_kd(points[mid + 1:], depth + 1),
    )


def build_manhole_tree(manholes: list[Manhole]) -> _KDNode | None:
    """Build a k-d tree over every manhole for nearest-distance lookups.

    Unlike :func:`build_manhole_index` this keeps *unnamed* manholes too:
    they cannot supply a name but they still count for distance reporting.
    """
    return _build_kd(list(manholes), 0)


def tree_nearest(
    root: _KDNode | None, x: float, y: float
) -> tuple[str | None, float | None]:
    """Return ``(name, distance)`` of the manhole nearest to ``(x, y)``.

    Visits the near child first and only recurses into the far child when the
    best-so-far sphere crosses the splitting plane, giving O(log n) on
    average.  An unnamed nearest manhole still supplies its distance but no
    name; ``(None, None)`` when the tree is empty.
    """
    best_name: str | None = None
    best_distance: float | None = None

    def visit(node: _KDNode | None) -> None:
        nonlocal best_name, best_distance
        if node is None:
            return
        manhole = node.manhole
        distance = math.hypot(x - manhole.x, y - manhole.y)
        if best_distance is None or distance < best_distance:
            best_distance = distance
            best_name = manhole.name or None
        query_coord = x if node.axis == 0 else y
        node_coord = manhole.x if node.axis == 0 else manhole.y
        diff = query_coord - node_coord
        near = node.left if diff < 0 else node.right
        far = node.right if diff < 0 else node.left
        visit(near)
        if best_distance is None or abs(diff) < best_distance:
            visit(far)

    visit(root)
    return best_name, best_distance


def build_manhole_index(
    manholes: list[Manhole],
) -> dict[tuple[float, float], list[Manhole]]:
    """Index named manholes by their coincidence key.

    Unnamed manholes cannot supply a value, so they are left out of the
    index (they still count for nearest-distance reporting).
    """
    index: dict[tuple[float, float], list[Manhole]] = collections.defaultdict(list)
    for manhole in manholes:
        if not manhole.name:
            continue
        index[match_key(manhole.x, manhole.y)].append(manhole)
    return dict(index)


def duplicate_names(manholes: list[Manhole]) -> list[str]:
    """Names shared by more than one manhole (a warning, not a blocker)."""
    counts = collections.Counter(m.name for m in manholes if m.name)
    return sorted(name for name, count in counts.items() if count > 1)


def endpoint_coords(
    parts: list[list[tuple[float, float]]],
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """Return ``(start, end)`` from the raw parts of a polyline.

    The start is the first vertex of the **first stored part** and the end is
    the last vertex of the **last stored part**.  A one-vertex stub part is
    kept as-is: dropping it would silently move which end counts as FROM.
    """
    if not parts:
        return None
    first_part = parts[0]
    last_part = parts[-1]
    if not first_part or not last_part:
        return None
    return first_part[0], last_part[-1]


def resolve_end(
    x: float,
    y: float,
    index: dict[tuple[float, float], list[Manhole]],
    tree: _KDNode | None,
) -> EndResolution:
    """Match one endpoint against the manhole index by coincidence key."""
    nearest_name, nearest_distance = tree_nearest(tree, x, y)
    hits = index.get(match_key(x, y), [])
    if not hits:
        return EndResolution(
            "unmatched", None, nearest_name, nearest_distance
        )
    if len(hits) > 1:
        # Stacked points at one key: no single name can be chosen.
        return EndResolution(
            "ambiguous", None, nearest_name, nearest_distance
        )
    return EndResolution(
        "matched", hits[0].name, nearest_name, nearest_distance
    )


def end_status(resolution: EndResolution, existing: object) -> str:
    """Combine a geometric resolution with the field's existing value."""
    if resolution.status == "ambiguous":
        return STATUS_AMBIGUOUS
    if resolution.status == "unmatched":
        return STATUS_UNMATCHED if is_blank(existing) else STATUS_UNSUPPORTED
    # matched
    if is_blank(existing):
        return STATUS_WRITE
    return (
        STATUS_MATCHES
        if str(existing).strip() == resolution.name
        else STATUS_CONFLICT
    )


def derive_main_status(
    from_resolution: EndResolution,
    to_resolution: EndResolution,
    from_status: str,
    to_status: str,
) -> str:
    """Summarise one main's outcome for the stdout roll-up."""
    if from_status in REVIEW_STATUSES or to_status in REVIEW_STATUSES:
        return "review"
    if (
        from_resolution.status == "matched"
        and to_resolution.status == "matched"
        and from_resolution.name == to_resolution.name
    ):
        return "same-both-ends"
    matched = sum(
        1
        for resolution in (from_resolution, to_resolution)
        if resolution.status == "matched"
    )
    if matched == 2:
        return "filled"
    if matched == 1:
        return "partial"
    return "unmatched"


def plan_mains(
    mains: list[Main], manholes: list[Manhole]
) -> tuple[list[MainResult], list[PlannedWrite]]:
    """Resolve every main end and collect the blank fields to fill.

    Each end is resolved independently: one dangling end never blocks the
    good end, and a conflict on ``FROMMH`` never blocks a blank ``TOMH``.
    """
    index = build_manhole_index(manholes)
    tree = build_manhole_tree(manholes)
    results: list[MainResult] = []
    writes: list[PlannedWrite] = []

    for main in mains:
        degenerate = any(len(part) < 2 for part in main.parts)
        coords = endpoint_coords(main.parts)
        if coords is None:
            # No vertex to anchor either end; report but never write.
            results.append(
                MainResult(
                    oid=main.oid,
                    facilityid=main.facilityid,
                    existing_from=main.existing_from,
                    existing_to=main.existing_to,
                    computed_from=None,
                    computed_to=None,
                    from_status=STATUS_UNMATCHED,
                    to_status=STATUS_UNMATCHED,
                    main_status="unmatched",
                    start_nearest=None,
                    start_dist=None,
                    end_nearest=None,
                    end_dist=None,
                    part_count=len(main.parts),
                    degenerate=True,
                )
            )
            continue

        (from_x, from_y), (to_x, to_y) = coords
        from_resolution = resolve_end(from_x, from_y, index, tree)
        to_resolution = resolve_end(to_x, to_y, index, tree)
        from_status = end_status(from_resolution, main.existing_from)
        to_status = end_status(to_resolution, main.existing_to)

        if from_resolution.status == "matched" and is_blank(main.existing_from):
            writes.append(
                PlannedWrite(main.oid, "from", from_resolution.name)
            )
        if to_resolution.status == "matched" and is_blank(main.existing_to):
            writes.append(PlannedWrite(main.oid, "to", to_resolution.name))

        results.append(
            MainResult(
                oid=main.oid,
                facilityid=main.facilityid,
                existing_from=main.existing_from,
                existing_to=main.existing_to,
                computed_from=from_resolution.name,
                computed_to=to_resolution.name,
                from_status=from_status,
                to_status=to_status,
                main_status=derive_main_status(
                    from_resolution, to_resolution, from_status, to_status
                ),
                start_nearest=from_resolution.nearest,
                start_dist=from_resolution.distance,
                end_nearest=to_resolution.nearest,
                end_dist=to_resolution.distance,
                part_count=len(main.parts),
                degenerate=degenerate,
            )
        )
    return results, writes


# ---------------------------------------------------------------------------
# Reading the feature classes (arcpy)
# ---------------------------------------------------------------------------


def describe_units(fc: str) -> tuple[str, str]:
    """Return (spatial reference name, linear unit name) for the dataset."""
    desc = arcpy.Describe(fc)
    spatial_reference = desc.spatialReference
    if spatial_reference is None:
        return "Unknown", ""
    return (
        spatial_reference.name or "Unknown",
        spatial_reference.linearUnitName or "",
    )


def field_info(fc: str) -> dict[str, object]:
    """Map lower-case field name -> the arcpy Field object."""
    return {f.name.lower(): f for f in arcpy.ListFields(fc)}


def read_manholes(fc: str, name_field: str) -> list[Manhole]:
    """Read every manhole's OID, name and position; skip null geometry."""
    manholes: list[Manhole] = []
    skipped = 0
    with arcpy.da.SearchCursor(
        fc, ["OID@", name_field, "SHAPE@XY"]
    ) as cursor:
        for oid, name, xy in cursor:
            if xy is None:
                skipped += 1
                continue
            x, y = xy
            manholes.append(
                Manhole(
                    oid=oid,
                    name="" if name is None else str(name).strip(),
                    x=float(x),
                    y=float(y),
                )
            )
    if skipped:
        print(
            f"warning: skipped {skipped} manhole(s) with null geometry.",
            file=sys.stderr,
        )
    return manholes


def read_mains(fc: str, from_field: str, to_field: str) -> list[Main]:
    """Read every main with raw parts (one-vertex parts are preserved)."""
    info = field_info(fc)
    facilityid_field = info.get("facilityid")
    fields = ["OID@"]
    if facilityid_field is not None:
        fields.append(facilityid_field.name)
    fields.extend([from_field, to_field, "SHAPE@"])

    mains: list[Main] = []
    skipped_null = 0
    skipped_empty = 0
    with arcpy.da.SearchCursor(fc, fields) as cursor:
        for row in cursor:
            position = 1
            facilityid = None
            if facilityid_field is not None:
                facilityid = row[position]
                position += 1
            existing_from = row[position]
            existing_to = row[position + 1]
            geometry = row[position + 2]
            if geometry is None:
                skipped_null += 1
                continue
            parts = [
                [(float(point.X), float(point.Y)) for point in part]
                for part in geometry
            ]
            if not parts:
                skipped_empty += 1
                continue
            mains.append(
                Main(
                    oid=row[0],
                    facilityid=facilityid,
                    existing_from=existing_from,
                    existing_to=existing_to,
                    parts=parts,
                )
            )
    if skipped_null:
        print(
            f"warning: skipped {skipped_null} main(s) with null geometry.",
            file=sys.stderr,
        )
    if skipped_empty:
        print(
            f"warning: skipped {skipped_empty} main(s) with no parts.",
            file=sys.stderr,
        )
    return mains


def _gdb_root(path: str) -> str | None:
    """Return the ``.gdb`` directory containing ``path``, or ``None``.

    ``arcpy.Describe(fc).path`` names the *feature dataset* when the class
    lives inside one, not the geodatabase root, so the root is recovered by
    walking up until a path component ends in ``.gdb`` (case-insensitive).
    """
    head = os.path.abspath(path)
    while True:
        if head.lower().endswith(".gdb"):
            return head
        parent = os.path.dirname(head)
        if parent == head:
            return None
        head = parent


def find_companion_mains(fc: str) -> str | None:
    """Find a conventional gravity-mains feature class beside ``fc``.

    Searches the containing file geodatabase recursively (``arcpy.da.Walk``
    descends into feature datasets), so a main stored in a different feature
    dataset than the manholes is still found.  The name is matched
    case-insensitively against ``SewerGravityMains`` or ``SewerMains``.
    """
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


# ---------------------------------------------------------------------------
# Writing (arcpy)
# ---------------------------------------------------------------------------


def backup_geodatabase(fc: str) -> str | None:
    """Copy the containing file geodatabase beside itself; return the copy."""
    workspace = arcpy.Describe(fc).path
    if not os.path.isdir(workspace) or not workspace.lower().endswith(".gdb"):
        print(
            "warning: could not identify a file geodatabase for backup "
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
            os.path.dirname(workspace),
            f"{stem}_backup_{stamp}_{counter}.gdb",
        )
        counter += 1
    print(f"Backing up {workspace}")
    print(f"        -> {destination}")
    shutil.copytree(
        workspace, destination, ignore=shutil.ignore_patterns("*.lock")
    )
    return destination


def apply_writes(
    fc: str,
    from_field: str,
    to_field: str,
    writes: list[PlannedWrite],
) -> tuple[int, int, int]:
    """Fill the planned blank fields inside one edit session.

    The blank check is repeated inside the cursor so a value that appeared
    after the read phase is never overwritten.  Returns
    ``(fields_written, rows_updated, fields_skipped)``.
    """
    targets: dict[int, dict[str, str]] = collections.defaultdict(dict)
    for write in writes:
        targets[write.oid][write.slot] = write.name

    workspace = arcpy.Describe(fc).path
    written_fields = 0
    written_rows = 0
    skipped_fields = 0

    editor = arcpy.da.Editor(workspace)
    editor.startEditing(False, False)  # (with_undo=False, multiuser_mode=False)
    operation_started = False
    saved = False
    try:
        editor.startOperation()
        operation_started = True
        with arcpy.da.UpdateCursor(
            fc, ["OID@", from_field, to_field]
        ) as cursor:
            for row in cursor:
                oid = row[0]
                wanted = targets.get(oid)
                if not wanted:
                    continue
                changed = False
                for index, slot in ((1, "from"), (2, "to")):
                    name = wanted.get(slot)
                    if name is None:
                        continue
                    if is_blank(row[index]):
                        row[index] = name
                        written_fields += 1
                        changed = True
                    else:
                        # Value appeared since the read; leave it alone.
                        skipped_fields += 1
                if changed:
                    cursor.updateRow(row)
                    written_rows += 1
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
    return written_fields, written_rows, skipped_fields


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _text(value: object) -> str:
    return "" if is_blank(value) else str(value).strip()


def _distance(value: float | None) -> str:
    return "" if value is None else f"{value:.6f}"


def write_report(path: str, results: list[MainResult]) -> None:
    """Write the full per-main contract to CSV."""
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "OID",
                "FACILITYID",
                "ExistingFrom",
                "ExistingTo",
                "ComputedFrom",
                "ComputedTo",
                "FromStatus",
                "ToStatus",
                "MainStatus",
                "StartNearest",
                "StartDist",
                "EndNearest",
                "EndDist",
            ]
        )
        for result in results:
            writer.writerow(
                [
                    result.oid,
                    _text(result.facilityid),
                    _text(result.existing_from),
                    _text(result.existing_to),
                    result.computed_from or "",
                    result.computed_to or "",
                    result.from_status,
                    result.to_status,
                    result.main_status,
                    result.start_nearest or "",
                    _distance(result.start_dist),
                    result.end_nearest or "",
                    _distance(result.end_dist),
                ]
            )
    print(f"Wrote report: {path}")


def _status_counts(results: list[MainResult]) -> dict[str, int]:
    counts: collections.Counter[str] = collections.Counter()
    for result in results:
        counts[result.from_status] += 1
        counts[result.to_status] += 1
    return counts


def existing_state_counts(
    results: list[MainResult],
) -> tuple[int, int, int, int, int]:
    """Count ends by existing-field state.

    Returns ``(blank, matches, conflict, unsupported, ambiguous)``.  ``blank``
    only counts fields whose existing value is empty *and* whose geometric
    resolution is unambiguous (``write`` or ``unmatched``).  ``ambiguous`` is
    kept separate because it is decided by geometry regardless of the existing
    value, so it must not be lumped into ``blank``.
    """
    counts = _status_counts(results)
    return (
        counts[STATUS_WRITE] + counts[STATUS_UNMATCHED],
        counts[STATUS_MATCHES],
        counts[STATUS_CONFLICT],
        counts[STATUS_UNSUPPORTED],
        counts[STATUS_AMBIGUOUS],
    )


def print_summary(
    manholes_fc: str,
    mains_fc: str,
    name_field: str,
    from_field: str,
    to_field: str,
    units: tuple[str, str],
    manholes: list[Manhole],
    results: list[MainResult],
    writes: list[PlannedWrite],
) -> int:
    """Print the fixed-width stdout report; return the review-row count."""
    sr_name, unit_label = units
    counts = _status_counts(results)
    matched = sum(counts[status] for status in MATCHED_STATUSES)
    unmatched = counts[STATUS_UNMATCHED]
    blank, existing_matches, conflicts, unsupported, ambiguous = (
        existing_state_counts(results)
    )
    review_rows = (
        counts[STATUS_CONFLICT]
        + counts[STATUS_AMBIGUOUS]
        + counts[STATUS_UNSUPPORTED]
    )
    ends = 2 * len(results)

    main_counts = collections.Counter(r.main_status for r in results)
    stacked = sum(1 for hits in build_manhole_index(manholes).values() if len(hits) > 1)

    print(f"Feature class : {manholes_fc}")
    print(f"Mains         : {mains_fc} ({len(results)} features)")
    print(
        f"Fields        : name {name_field!r}, from {from_field!r}, "
        f"to {to_field!r}"
    )
    print(f"Spatial ref   : {sr_name}")
    print(f"Linear unit   : {unit_label}")
    named = sum(1 for m in manholes if m.name)
    print(
        f"Manholes      : {len(manholes)} examined, {named} named, "
        f"{len(manholes) - named} unnamed, {stacked} stacked key(s)"
    )
    print(
        f"Ends          : {ends} examined, {matched} matched, "
        f"{unmatched} unmatched, {ambiguous} ambiguous"
    )
    print(
        f"Existing      : {blank} blank, {existing_matches} matches, "
        f"{conflicts} conflict, {unsupported} unsupported, "
        f"{ambiguous} ambiguous"
    )
    print(
        f"Writable      : {len(writes)} field(s) across "
        f"{len({w.oid for w in writes})} main(s)"
    )
    print(
        f"Mains         : {main_counts.get('filled', 0)} filled, "
        f"{main_counts.get('partial', 0)} partial, "
        f"{main_counts.get('unmatched', 0)} unmatched, "
        f"{review_rows} review row(s), "
        f"{main_counts.get('same-both-ends', 0)} same-both-ends"
    )

    dangling = [
        (result.oid, result.facilityid, "FROM", result.start_nearest, result.start_dist)
        for result in results
        if result.from_status in (STATUS_UNMATCHED, STATUS_UNSUPPORTED)
    ] + [
        (result.oid, result.facilityid, "TO", result.end_nearest, result.end_dist)
        for result in results
        if result.to_status in (STATUS_UNMATCHED, STATUS_UNSUPPORTED)
    ]
    if dangling:
        print()
        print("Dangling ends (no manhole at the 6-decimal key):")
        header = (
            f"{'OID':>6}  {'FACILITYID':<12}  {'End':<5}  "
            f"{'Nearest':<12}  {'Dist':>12}"
        )
        print(header)
        print("-" * len(header))
        for oid, facilityid, end, nearest, distance in dangling:
            print(
                f"{oid:>6}  {_text(facilityid):<12.12}  {end:<5}  "
                f"{(nearest or '(none)'):<12.12}  "
                f"{_distance(distance):>12}"
            )

    if review_rows:
        print()
        print("Rows needing a human decision:")
        header = (
            f"{'OID':>6}  {'Field':<5}  {'Existing':<12}  "
            f"{'Computed':<12}  Status"
        )
        print(header)
        print("-" * len(header))
        for result in results:
            for field_name, status, existing, computed in (
                ("FROM", result.from_status, result.existing_from, result.computed_from),
                ("TO", result.to_status, result.existing_to, result.computed_to),
            ):
                if status not in REVIEW_STATUSES:
                    continue
                print(
                    f"{result.oid:>6}  {field_name:<5}  "
                    f"{(_text(existing) or '(blank)'):<12.12}  "
                    f"{(computed or '(none)'):<12.12}  {status}"
                )

    flagged = [r for r in results if r.multipart or r.degenerate]
    if flagged:
        print()
        print("Multi-part or degenerate mains (storage order, not connectivity):")
        header = f"{'OID':>6}  {'FACILITYID':<12}  {'Parts':>5}  Note"
        print(header)
        print("-" * len(header))
        for result in flagged:
            note = []
            if result.multipart:
                note.append("multi-part")
            if result.degenerate:
                note.append("part with <2 vertices")
            print(
                f"{result.oid:>6}  {_text(result.facilityid):<12.12}  "
                f"{result.part_count:>5}  {', '.join(note)}"
            )

    return review_rows


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Fill FROMMH/TOMH from the manhole at each main's first and last "
            "vertex (digitizing direction). Exact 6-decimal coincidence only; "
            "blanks only; dry run unless --apply."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "feature_class", help="Path to the manhole point feature class"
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
        "--name-field",
        default=DEFAULT_NAME_FIELD,
        help="Manhole-name field to read",
    )
    parser.add_argument(
        "--from-field",
        default=DEFAULT_FROM_FIELD,
        help="Main field receiving the start manhole name",
    )
    parser.add_argument(
        "--to-field",
        default=DEFAULT_TO_FIELD,
        help="Main field receiving the end manhole name",
    )
    parser.add_argument(
        "--report", metavar="CSV", help="Write the per-main contract to CSV"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the blanks (default is a dry run)",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip the automatic geodatabase backup when applying",
    )
    args = parser.parse_args(argv)
    if args.from_field.lower() == args.to_field.lower():
        parser.error("--from-field and --to-field must differ")
    return args


def report_error(exc: BaseException) -> int:
    """Print an error, with a hint when it looks like a workspace lock."""
    message = str(exc)
    print(f"error: {message}", file=sys.stderr)
    lowered = message.lower()
    if any(hint in lowered for hint in LOCK_HINTS):
        print(
            "The workspace appears to be locked. Close ArcGIS Pro (or any "
            "other application using this geodatabase) and try again.",
            file=sys.stderr,
        )
    return 2


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if not arcpy.Exists(args.feature_class):
        print(
            f"error: feature class not found: {args.feature_class}",
            file=sys.stderr,
        )
        return 2

    manhole_fields = field_info(args.feature_class)
    if args.name_field.lower() not in manhole_fields:
        print(
            f"error: field {args.name_field!r} not found in "
            f"{args.feature_class}",
            file=sys.stderr,
        )
        return 2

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

    main_fields = field_info(mains_fc)
    for label, name in (
        ("--from-field", args.from_field),
        ("--to-field", args.to_field),
    ):
        if name.lower() not in main_fields:
            print(
                f"error: field {name!r} ({label}) not found in {mains_fc}",
                file=sys.stderr,
            )
            return 2

    manholes = read_manholes(args.feature_class, args.name_field)
    mains = read_mains(mains_fc, args.from_field, args.to_field)

    units = describe_units(args.feature_class)
    if units[1] and "degree" in units[1].lower():
        print(
            f"warning: linear unit is {units[1]!r}; the 6-decimal match key "
            "is ~1e-6 degree (about 0.1 m), so near-coincident but not "
            "identical endpoints may be snapped together. Project to a "
            "linear unit for strict coincidence.",
            file=sys.stderr,
        )

    # A name that cannot fit the destination field would be truncated by
    # arcpy; refuse before doing anything.
    field_limit = min(
        int(getattr(main_fields[args.from_field.lower()], "length", 0) or 0),
        int(getattr(main_fields[args.to_field.lower()], "length", 0) or 0),
    )
    if field_limit:
        longest = max((len(m.name) for m in manholes if m.name), default=0)
        if longest > field_limit:
            print(
                f"error: a manhole name is {longest} character(s) but "
                f"{args.from_field}/{args.to_field} hold only {field_limit}",
                file=sys.stderr,
            )
            return 2

    for name in duplicate_names(manholes):
        print(
            f"warning: name {name!r} appears on more than one manhole.",
            file=sys.stderr,
        )

    results, writes = plan_mains(mains, manholes)
    counts = _status_counts(results)
    matched = sum(counts[status] for status in MATCHED_STATUSES)
    if matched == 0:
        if not results:
            print(
                "error: the mains feature class has no features to populate.",
                file=sys.stderr,
            )
        else:
            print(
                "error: not a single main end matched a manhole; the feature "
                "classes or their spatial reference are probably wrong.",
                file=sys.stderr,
            )
        return 2

    review_rows = print_summary(
        args.feature_class,
        mains_fc,
        args.name_field,
        args.from_field,
        args.to_field,
        units,
        manholes,
        results,
        writes,
    )

    if args.report:
        try:
            write_report(args.report, results)
        except OSError as exc:
            print(f"warning: could not write report: {exc}", file=sys.stderr)

    written_fields = 0
    written_rows = 0
    skipped_fields = 0
    if args.apply:
        print()
        if not args.no_backup:
            try:
                destination = backup_geodatabase(mains_fc)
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
        if writes:
            written_fields, written_rows, skipped_fields = apply_writes(
                mains_fc, args.from_field, args.to_field, writes
            )
        print(
            f"Applied: {written_fields} field(s) written across "
            f"{written_rows} main(s)."
        )
        if skipped_fields:
            print(
                f"         {skipped_fields} field(s) changed after the read "
                "phase and were left untouched."
            )
    else:
        print()
        print(
            "Dry run: no changes written. Re-run with --apply to fill blanks."
        )

    print()
    print("Summary")
    print(f"  mains     : {len(results)}")
    print(f"  matched   : {matched}")
    print(f"  writable  : {len(writes)}")
    print(f"  unmatched : {counts[STATUS_UNMATCHED]}")
    print(f"  review    : {review_rows}")
    if args.apply:
        print(f"  written   : {written_fields}")
    return 1 if review_rows else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - last-resort clean exit
        sys.exit(report_error(exc))
