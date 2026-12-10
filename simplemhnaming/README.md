# Manhole numbering

`name_manholes.py` gives manholes a deterministic, flow-based name along the
sewer-main network:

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

## Usage

Run with the Python environment that ships with ArcGIS Pro (only `arcpy` is
required):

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

Close ArcGIS Pro (and anything else holding the geodatabase) before `--apply`.
A locked workspace produces a clear error telling you so. Reads generally still
work while Pro is open, so a preview with `--report` / `--html` is always safe.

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

## Checking the result

Two checkers re-derive the network and report on it. Both exit 1 on findings,
0 otherwise, so either can gate `--apply`:

- `check_invert_flow.py` — every pipe whose two ends have a sensical invert-in
  must run downhill (upstream invert >= downstream invert). The worst
  violations print first. The names it reports are the ones
  `name_manholes.py` proposes, NC ordering included.
- `check_mains_direction.py FEATURE_CLASS --anchor-oids 56,57` — every main
  must be digitized start → end in the flow direction. `--report` writes the
  per-main result to CSV.

Both take the invert-in elevations from `INVERT1HIGHELEV`, ignoring values
under 1,000 ft (the bogus ~50 ft entries). `fix_nc_order.py` remains as a thin
wrapper around `name_manholes.py`: the invert-based NC ordering it introduced
now runs there on every call.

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
- `test_name_manholes.py` covers the pure-Python logic (graph building, ring
  wrap-around, NC ordering, numbering) and needs no ArcGIS Pro — `arcpy` is
  stubbed in memory when it is not installed: `python test_name_manholes.py`.
