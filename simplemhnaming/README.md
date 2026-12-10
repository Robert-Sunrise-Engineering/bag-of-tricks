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
| `--order` | `rows` | `rows` = north-to-south bands; `east` = nearest eastern step (see below) |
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
