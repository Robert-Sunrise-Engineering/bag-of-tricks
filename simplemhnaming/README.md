# Manhole naming

`name_manholes.py` fills NULL or blank manhole-name values in a point feature
class with a deterministic, spatially meaningful `MH-###` convention. It never
touches a name that already has content.

The default is a **dry run**: it prints every proposed name and writes nothing.
`--apply` performs the update and backs up the file geodatabase first.

## Usage

Run with the Python environment that ships with ArcGIS Pro (only `arcpy` is
required):

```powershell
$py = "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe"

# Preview: no writes, plus CSV and HTML review artifacts
& $py .\name_manholes.py `
  "C:\path\to\scratch.gdb\SewerManholes" `
  --row-height 200 --report preview.csv --html preview.html

# Apply (backs up scratch.gdb to scratch_backup_YYYYMMDD_HHMMSS.gdb)
& $py .\name_manholes.py `
  "C:\path\to\scratch.gdb\SewerManholes" `
  --row-height 200 --apply
```

Options:

| Option | Default | Meaning |
|---|---|---|
| `--field` | `SSMHNAME` | Name field to fill |
| `--row-height` | `200` | Row (band) height, in the feature class's linear unit |
| `--prefix` | `MH-` | Prefix before the number |
| `--digits` | `3` | Zero-pad width (`MH-001`); wider numbers simply widen |
| `--order` | `rows` | `rows` = north-to-south bands; `east` = nearest eastern step; `network` = follow the sewer mains |
| `--mains FEATURE_CLASS` | auto | Main-line class for `network` order and the HTML overlay; auto-detects `SewerGravityMains` / `SewerMains` |
| `--mains-tolerance` | `10` | Distance within which a manhole counts as being on a main |
| `--start-oid OID` | – | With `--order network`, make this manhole `MH-001`; use `farthest` for the manhole with the greatest network distance from the existing names |
| `--disconnected-last` | off | With `--order network`, number the connected network first and the off-network components last |
| `--nc-suffix SUFFIX` | – | Append a suffix to off-network names (for example `NC` → `MH-099NC`) |
| `--renumber` | off | Recompute names for every manhole except the anchor OIDs (overwrites existing names) |
| `--anchor-oids OIDs` | – | Comma-separated OIDs preserved by `--renumber`, e.g. `56,57` |
| `--report CSV` | – | Write the full OID → name mapping |
| `--html HTML` | – | Write a labeled SVG scatter preview |
| `--apply` | off | Write the proposed names |
| `--no-backup` | off | Skip the automatic geodatabase backup |

Close ArcGIS Pro (and anything else holding the geodatabase) before `--apply`.
A locked workspace produces a clear error telling you so. Reads generally still
work while Pro is open, so a preview with `--report` / `--html` is always safe.

## Numbering order

Names are assigned in reading-English order:

1. Sort every unnamed point north to south (descending Y).
2. Take the northernmost remaining point as the seed of a new **row**. Every
   remaining point within `--row-height` of the seed's Y joins that row.
3. Sort the row west to east (ascending X, then OID as a tie-break) and number
   it left to right.
4. Repeat with the next northernmost point.

Anchoring rows on the northernmost remaining point (rather than fixed latitude
lines) guarantees `MH-001` is the northernmost manhole. `--row-height` is the
only tuning knob; raise it to merge sparse outliers into neighbouring rows.

Numbers already used by existing names matching `<prefix><digits>` (for example
`MH-300`) are skipped, so a re-run after a partial apply cannot create duplicate
names. Numbers wider than `--digits` widen automatically instead of overflowing.

### East mode (`--order east`)

`--order east` keeps `MH-001` on the northernmost manhole, then repeatedly
numbers the nearest unvisited manhole strictly to the east. When a pass reaches
the eastern edge (no unvisited manhole remains to the east), the next pass
starts at the northernmost unvisited manhole and sweeps east again. This follows
the natural eastward run of each group of points instead of cutting fixed
latitude bands, and typically produces fewer, longer passes than `rows`.

```powershell
& $py .\name_manholes.py "....\scratch.gdb\SewerManholes" `
  --order east --report east_preview.csv --html east_preview.html
```

In east mode the HTML preview omits the latitude bands; the numbered labels show
the order directly.

### Network mode (`--order network`)

This mode uses the sewer mains so consecutive numbers run along the pipes and
the highest numbers finish at the manholes that already have names.

1. Build a graph from the main lines: every manhole within `--mains-tolerance`
   of a main is attached to it, and consecutive manholes along the same main are
   linked, weighted by distance along the main.
2. Root the network at the already-named manholes (`MH-300` / `MH-301` here).
3. Traverse each connected component depth-first in post-order. Outer branches
   are numbered first and the traversal root is last, so the sequence always
   converges on the existing names.
4. Components that are not connected to the existing names are numbered first,
   so they occupy the low numbers and the high end stays next to the existing
   names.

With this dataset the main network contains 100 manholes. `MH-106` lands on
OID 55, 401 ft from `MH-300`; 76% of consecutive numbers share a main, and the
final run (`MH-099` … `MH-106`) walks continuously into `MH-300` / `MH-301`.
The eight off-network manholes take `MH-001` … `MH-008`.

```powershell
& $py .\name_manholes.py "....\scratch.gdb\SewerManholes" `
  --order network --report network_preview.csv --html network_preview.html
```

The HTML preview draws the mains beneath the numbered manholes, so the roll is
easy to check. A pure distance-based sort (not implemented) would put the
closest manholes on the highest numbers but jump randomly between branches
rather than following the pipes.

Use `--start-oid` to choose where the roll begins. The start manhole becomes
`MH-001`; its opening run along the mains is kept contiguous, the off-network
manholes follow, and the rest of the network then rolls on to the existing
names. For example:

```powershell
& $py .\name_manholes.py "....\scratch.gdb\SewerManholes" `
  --order network --start-oid 87 --report network87_preview.csv --html network87_preview.html
```

With the sample data this gives `MH-001` = OID 87 and the opening run
87 → 88 → 89 → 90 → 91 → 28 → 27 → 26 → 25 → 24.

Use `--start-oid farthest` instead of an OID to let the network pick the start:
it chooses the unnamed manhole with the greatest network distance from the
existing names (the sink). With the sample data that is OID 87, 8,674 ft from
MH-300. Pair it with `--disconnected-last --nc-suffix NC` to match the
connected-first convention:

```powershell
& $py .\name_manholes.py "....\scratch.gdb\SewerManholes" `
  --order network --start-oid farthest --disconnected-last --nc-suffix NC `
  --report farthest_preview.csv --html farthest_preview.html
```

To renumber manholes that already have names, add `--renumber` with the OIDs
to preserve. The tool backs up the geodatabase first, then rewrites every
other name in one edit session:

```powershell
& $py .\name_manholes.py "....\scratch.gdb\SewerManholes" `
  --order network --start-oid farthest --disconnected-last --nc-suffix NC `
  --renumber --anchor-oids 56,57 --apply
```

## Example output

```
Feature class : ...\scratch.gdb\SewerManholes
Field         : SSMHNAME
Spatial ref   : NAD_1983_StatePlane_Colorado_North_FIPS_0501_Feet
Linear unit   : Foot_US (used by --row-height)
Row height    : 200 Foot_US
Points        : 108 examined, 106 missing, 2 already named
Rows          : 19
Numbers in use: [300, 301]

   OID  Current       Proposed                   X                 Y   Row
--------------------------------------------------------------------------
   ...
```

`preview.html` renders the same assignment as a labeled scatter with
alternating row bands, so the numbering can be checked without opening Pro.

## Verification checklist

After `--apply`:

1. `SSMHNAME IS NULL` count is 0 (and no blank strings remain).
2. 108 distinct names exist.
3. `MH-300` / `MH-301` are still present and unchanged.
4. Re-running the preview reports 0 missing and 0 proposed changes (idempotent).

## Notes

- Editor tracking is not enabled on this data, so `last_edited_user` /
  `last_edited_date` do not update automatically. The script leaves them alone.
- This feature class requires an edit session to update, so the write runs
  inside `arcpy.da.Editor` (save on success, discard on failure) with a single
  `arcpy.da.UpdateCursor`.
<!-- Generated previews are intentionally not committed. -->
