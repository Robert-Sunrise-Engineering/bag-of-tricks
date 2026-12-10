# Manhole numbering

Deterministic, flow-based manhole naming along a sewer-main network, plus two
read-only checkers that verify the result. Everything runs against a file
geodatabase with the ArcGIS Pro Python environment.

> **Start here if you've forgotten everything.** The commands below are the
> complete workflow for *this* dataset (`scratch.gdb\SewerManholes`). Read on
> only for the details you need.

## TL;DR — this dataset

```powershell
$py = "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe"

# 1. Preview (dry run — writes nothing). Review preview.csv / preview.html.
& $py .\name_manholes.py .\scratch.gdb\SewerManholes `
  --anchor-oids 56,57 --report preview.csv --html preview.html

# 2. Verify (both read-only; see "Exit codes" below).
& $py .\check_invert_flow.py
& $py .\check_mains_direction.py .\scratch.gdb\SewerManholes --anchor-oids 56,57

# 3. Apply — writes the names AND backs up scratch.gdb automatically.
#    Close ArcGIS Pro first (a locked workspace will refuse the write).
& $py .\name_manholes.py .\scratch.gdb\SewerManholes --anchor-oids 56,57 --apply

# Optional: offline unit tests (no ArcGIS Pro needed).
& $py .\test_name_manholes.py
```

Key facts for this dataset:

| Thing | Value |
|---|---|
| Feature class | `scratch.gdb\SewerManholes` |
| Mains feature class | `SewerGravityMains` (auto-detected) |
| Name field | `SSMHNAME` |
| Invert-in field | `INVERT1HIGHELEV` |
| Anchor (sink) OIDs | `56` (= `MH-300`) and `57` (= `MH-301`) — **never renamed** |
| Known quirk | `MH-096 → MH-098` rises 0.36 ft against flow; checkers flag it (expected) |

The anchor OIDs are dataset-specific. On a different network, pass the OIDs of
the existing *named* manholes at the downstream sink.

## What it does

`name_manholes.py` gives manholes a deterministic, flow-based name:

- Numbering starts at the manhole with the **greatest network distance from the
  sink** — the existing named manholes (`MH-300` / `MH-301` here).
- It rolls through the mains in flow order, so every junction is numbered after
  all of the manholes upstream of it, and finishes at the sink.
- Manholes connected to the main network are numbered first.
- Manholes **not connected** to the main network are numbered last with an
  `NC` suffix: `MH-099NC`, `MH-100NC`, …, in invert-in flow order where the
  surveyed elevations say which way is downhill.
- The anchor manholes are never renamed; every other manhole is recomputed.

The default is a **dry run**. `--apply` writes the names and backs up the file
geodatabase first.

## Prerequisites

- **Python**: the one that ships with ArcGIS Pro — not the system `python`
  (which is often a Microsoft Store stub that prints "Python was not found").
  ```
  C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe
  ```
- **arcpy**: included in the above environment; nothing else to install.
- **Data layout**: the manhole point class and a `SewerGravityMains` /
  `SewerMains` line class in the same geodatabase. The mains class is
  auto-detected; pass `--mains` to override.
- **Locks**: `--apply` needs the geodatabase closed (ArcGIS Pro and anything
  else using it). Reads and dry runs work while Pro is open.

## Usage

```powershell
$py = "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe"

# Preview: no writes, plus CSV and HTML review artifacts
& $py .\name_manholes.py `
  "C:\path\to\scratch.gdb\SewerManholes" `
  --anchor-oids 56,57 --report preview.csv --html preview.html

# Apply (backs up scratch.gdb to scratch_backup_YYYYMMDD_HHMMSS.gdb)
& $py .\name_manholes.py `
  "C:\path\to\scratch.gdb\SewerManholes" `
  --anchor-oids 56,57 --apply
```

Options:

| Option | Default | Meaning |
|---|---|---|
| `--field` | `SSMHNAME` | Name field to rewrite |
| `--mains FEATURE_CLASS` | auto | Main-line class; auto-detects `SewerGravityMains` / `SewerMains` |
| `--mains-tolerance` | `10` | Distance within which a manhole counts as being on a main |
| `--anchor-oids OIDS` | required | Comma-separated OIDs of the existing named manholes (the sink); never renamed |
| `--report CSV` | – | Write the full OID → name mapping |
| `--html HTML` | – | Write a labeled SVG scatter with the mains drawn underneath |
| `--apply` | off | Write the names |
| `--no-backup` | off | Skip the automatic geodatabase backup |

`fix_nc_order.py` is a thin wrapper around `name_manholes.py` (the invert-based
NC ordering it introduced now runs there on every call); it accepts the same
arguments. Kept so old invocations keep working.

## Checking the result

Two checkers re-derive the network and report on it. Both are **read-only**.

- `check_invert_flow.py` — every pipe whose two ends have a sensical invert-in
  must run downhill (upstream invert >= downstream invert). The worst
  violations print first. The names it reports are the ones `name_manholes.py`
  proposes, NC ordering included.
- `check_mains_direction.py FEATURE_CLASS --anchor-oids 56,57 [--report CSV]`
  — every main must be digitized start → end in the flow direction.

Both take the invert-in elevations from `INVERT1HIGHELEV`, ignoring values
under 1,000 ft (the bogus ~50 ft entries).

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Clean / no findings |
| `1` | Findings (a checker found a violation or reversed main) |
| `2` | Error (bad arguments, missing feature class, lock, …) |

`check_invert_flow.py` currently exits `1` because of the one known exception
(`MH-096 → MH-098`, 0.36 ft uphill over 396 ft) — that is expected, not a
fault. If it reports anything *else*, investigate.

### Important: `check_invert_flow.py` is hardcoded

Unlike the other scripts, `check_invert_flow.py` takes **no command-line
arguments**. Its feature class, anchor OIDs and field names are constants at
the top of the file:

```python
FC = r"C:\Users\user\projects\bag-of-tricks\simplemhnaming\scratch.gdb\SewerManholes"
FIELD = nm.DEFAULT_FIELD              # SSMHNAME
INVERT_FIELD = nm.DEFAULT_INVERT_FIELD  # INVERT1HIGHELEV
ANCHORS = {56, 57}
TOLERANCE = nm.DEFAULT_MAINS_TOLERANCE  # 10.0
```

Edit those before running it against a different dataset.

## Offline unit tests

`test_name_manholes.py` covers the pure-Python logic (graph building, ring
wrap-around, NC ordering, numbering). It needs no ArcGIS Pro — `arcpy` is
stubbed in memory when it is not installed (as an in-memory module, never a
file that could shadow the real `arcpy`):

```powershell
& $py .\test_name_manholes.py   # or: python test_name_manholes.py (any Python 3)
```

Exits `0` when every check passes, `1` otherwise. Run this after touching the
logic in `name_manholes.py`.

## How the order is built

1. Build a graph from the main lines: every manhole within `--mains-tolerance`
   of a main is attached to it, and consecutive manholes along the same main
   are linked, weighted by distance along the main. A part whose two ends are
   within `--mains-tolerance` of each other is a ring: its last and first
   manhole are linked across the seam (digitized rings rarely close to the
   last decimal, so a small seam gap is expected and counted in the weight).
2. Choose the global start: the manhole with the greatest shortest-path
   distance from the anchors. The network holding the start manhole is
   numbered first, then the other anchor-connected networks by size.
3. Order each anchor-connected component by descending network distance from
   the sink. The farthest manhole is numbered first and the sink-adjacent
   manhole last, so a junction always receives a higher number than every
   manhole upstream of it — and the ordering stays correct when mains form
   loops.
4. Number components that contain an anchor first; number components with no
   anchor last, appending `NC` to their names. Within an NC group — which has
   no sink to give it a flow order — the invert-in elevation supplies one:
   high invert first. A manhole with a bogus/null invert inherits the mean of
   its sensible neighbours in the group; one with no elevation information at
   all keeps its DFS order after them.

Names are `MH-001`, `MH-002`, …, zero-padded to three digits. Anchor numbers
(e.g. 300, 301) are skipped so no duplicate is created.

With the sample data:

- `MH-001` = OID 87, 8,674 ft from MH-300 (the farthest manhole)
- `MH-098` = OID 55, 401 ft from MH-300
- `MH-099NC` … `MH-106NC` = the eight manholes outside the main network
- `MH-300` / `MH-301` unchanged

## Verification checklist

After `--apply`:

1. The anchor names are unchanged.
2. The proposed mapping in the CSV matches the feature class.
3. The connected roll ends at the manhole beside the anchor.
4. Off-network manholes carry the `NC` suffix.
5. Re-running the preview produces the same mapping (deterministic).

## Files in this directory

| File / folder | What it is |
|---|---|
| `name_manholes.py` | Main numbering tool (dry run by default; `--apply` writes) |
| `check_invert_flow.py` | Read-only invert-flow checker (hardcoded paths) |
| `check_mains_direction.py` | Read-only digitizing-direction checker |
| `fix_nc_order.py` | Thin wrapper around `name_manholes.py` |
| `test_name_manholes.py` | Offline unit tests (no arcpy needed) |
| `scratch.gdb` | **The live data.** Do not delete. |
| `scratch_backup_*.gdb` | Automatic pre-`--apply` backups; safe to delete once you're happy |
| `*.csv` / `*.html` | Preview/check artifacts from earlier runs; safe to regenerate |

## Notes

- Editor tracking is not enabled on this data, so `last_edited_user` /
  `last_edited_date` do not update automatically. The script leaves them alone.
- This feature class requires an edit session, so the write runs inside
  `arcpy.da.Editor` (save on success, discard on failure) with a single
  `arcpy.da.UpdateCursor`.
- The mains contain a loop; the flow numbering remains consistent through it
  (two flow paths merge at the downstream junction).
- If the anchor manholes sit in several disconnected networks (multiple
  sinks), each sink's component is numbered independently and reported with a
  `Branch ends at` line in the summary.
- `--apply` copies the whole `.gdb` first (ignoring `*.lock`); use
  `--no-backup` only when you are certain you do not want that snapshot.
