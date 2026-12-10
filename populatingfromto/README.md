# populate FROMMH / TOMH from manhole names

Fills `FROMMH` and `TOMH` on `SewerGravityMains` from the manhole at each
polyline's **first** and **last** vertex. Direction is the digitizing
direction exactly as drawn — no invert/flow analysis and no geometry edits.

`populate_from_to.py` is self-contained (`arcpy` only) and runs in the
ArcGIS Pro Python environment.

## Rules

- **Exact coincidence only.** An endpoint is linked to a manhole when both
  round to the same 6-decimal (about 1e-6 US survey foot) key. That key is
  the float-noise epsilon, not a snap radius: real multi-foot gaps stay
  unmatched and are reported, never snapped.
- **Blanks only.** An existing value is never overwritten. When geometry
  disagrees with an existing value it is reported as `conflict`, not written.
- **Dry run by default.** `--apply` writes the blanks and copies the file
  geodatabase to `<stem>_backup_<stamp>.gdb` first.
- **Per-end resolution.** One dangling end never blocks the good end, and a
  conflict on `FROMMH` never blocks a blank `TOMH`.

## Usage

```powershell
$py = "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe"

# Preview (writes nothing) and save the per-main contract
& $py .\populate_from_to.py scratch.gdb\SewerManholes --report fromto_dry.csv

# Fill the blanks (makes a timestamped geodatabase backup first)
& $py .\populate_from_to.py scratch.gdb\SewerManholes --apply
```

The mains feature class is auto-detected in the same geodatabase as the
manholes (searched recursively, so a main in a different feature dataset is
still found) as `SewerGravityMains` or `SewerMains`; pass `--mains <fc>` to
override. The
field names default to `SSMHNAME`, `FROMMH`, `TOMH` and can be changed with
`--name-field`, `--from-field`, `--to-field`. `--no-backup` skips the copy.

Close ArcGIS Pro before `--apply`; a read can share the database, but an
open session must not. A workspace lock is reported with a hint, as exit 2.

## Report columns

`OID, FACILITYID, ExistingFrom, ExistingTo, ComputedFrom, ComputedTo,
FromStatus, ToStatus, MainStatus`

Per-end statuses are `write`, `matches`,
`conflict`, `unmatched`, `unsupported` (non-blank value with no manhole at
the key) and `ambiguous` (stacked manholes). `MainStatus` is `filled`,
`partial`, `unmatched`, `review`, or `same-both-ends` (a loop digitized back
to its own manhole; both fields get that name and it is flagged, not fatal).

## Exit codes

| code | meaning |
|---|---|
| 0 | ran clean; dangling ends are normal QA output |
| 1 | rows need a human decision (`conflict`, `ambiguous`, `unsupported`) |
| 2 | error (bad inputs/CRS, backup failed, workspace lock, ...) |

## Group 2 derived fields

`populate_group2.py` fills the fields that follow from data already in the
geodatabase, for blanks only:

| field | source |
|---|---|
| `SewerGravityMains.UPELEV` | `INVERT1HIGHELEV` at the `FROMMH` manhole |
| `SewerGravityMains.DOWNELEV` | `INVERT1HIGHELEV` at the `TOMH` manhole |
| `SewerGravityMains.SLOPE` | `(UPELEV - DOWNELEV) / Shape_Length`, stored as a **percent to 0.01%** |
| `SewerGravityMains.DEPTH` | median of the two endpoint manhole depths, inches → **decimal feet**; both ends required |
| `SewerManholes.GPSDATE` | calendar date of `ESRIGNSS_FIXDATETIME` |

SLOPE is deliberately a percent: as-built sewer profiles label grade in
percent to the nearest hundredth (e.g. `0.40%`). Esri's stock `Line - Main
Slope` attribute rule stores the raw ft/ft ratio, so this is an intentional
departure from that rule. Use `--slope-units ratio` to store ft/ft instead.

Elevations are copied at the source manhole inverts' full precision. A main
whose from-invert is lower than its to-invert is reported as `reversal` and
its SLOPE is left blank rather than writing a negative grade. Missing
endpoint names, inverts or depths are reported and left blank.

`INVERT1HIGHELEV` is a single manhole invert: it equals `RIMELEV − DEPTH/12`
exactly on every populated record. `UPELEV`, `DOWNELEV` and `SLOPE` are
therefore **manhole-to-manhole reference approximations**, not per-pipe
surveyed inverts. A manhole with two or more pipes can have a different
invert for each pipe; those per-pipe values are not in the geodatabase.

```powershell
$py = "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe"

# Preview and save the per-main contract
& $py .\populate_group2.py scratch.gdb\SewerManholes `
    --report group2_dry.csv --manhole-report group2_manholes_dry.csv

# Fill the blanks (makes a timestamped geodatabase backup first)
& $py .\populate_group2.py scratch.gdb\SewerManholes --apply
```

Main report columns: `OID, FACILITYID, FROMMH, TOMH, UPELEV_Existing,
UPELEV_New, DOWNELEV_Existing, DOWNELEV_New, SLOPE_Existing, SLOPE_New,
DEPTH_Existing, DEPTH_New, UPELEV_Status, DOWNELEV_Status, SLOPE_Status,
DEPTH_Status, MainStatus, Notes`. Manhole report columns: `OID, SSMHNAME,
GPSDATE_Existing, GPSDATE_New, Status`.

Exit codes match `populate_from_to.py`: `1` when a reversal or conflict needs
review.

## Manhole FLOWDIR

`populate_flowdir.py` fills blank `FLOWDIR` from the connected pipe network:

- one pipe direction at the manhole → that direction
- several pipes → the direction of the single neighbour whose
  `INVERT1HIGHELEV` is lower (the downhill/outgoing pipe)
- no pipe, no lower neighbour (sump), or multiple downhill directions →
  left blank and reported

Existing values are never overwritten. The rule agrees with 76 of 77
populated multi-pipe cases; a disagreement is reported as `conflict`.

```powershell
& $py .\populate_flowdir.py scratch.gdb\SewerManholes --report flowdir_dry.csv
& $py .\populate_flowdir.py scratch.gdb\SewerManholes --apply
```

On this dataset it filled 23 of 29 blanks. Six remain blank: four manholes
with no connected pipe (`MH-099NC`, `MH-100NC`, `MH-105NC`, `MH-106NC`), one
sump (`MH-078`), and one split with two downhill directions (`MH-028`).

## Manhole inverts and flow summary

`INVERT2`, `INVERT3` and `INVERTOUTELEV` are **not calculated**. The
geodatabase contains one invert per manhole (`INVERT1HIGHELEV`), so every
connected pipe end at a manhole necessarily carries the same elevation.
There is no independent per-pipe invert to recover. The only exceptions are
four free-text `COMMENTNOTES` entries that give an outgoing depth
(`MH-008`, `MH-052`, `MH-078`, `MH-086`); those can be converted manually
with `RIMELEV − depth/12`. `MH-090`'s populated `INVERTOUTELEV = 82.9` is
actually its depth (83.0 in), not an elevation.

`SUMFLOW` is also left blank: there is no flow value in the database. A
Manning full-flow capacity could be accumulated through the invert-directed
network, but that is a hydraulic model, not a derivation from existing flow
measurements.

## Tests

```powershell
& $py .\test_populate_from_to.py
& $py .\test_populate_group2.py
& $py .\test_populate_flowdir.py
```

Pure-Python checks for the matching, blank handling, per-end planning and
endpoint selection; `arcpy` is stubbed in memory so ArcGIS Pro is not
needed. `test_populate_group2.py` covers the slope/depth/elevation planning
and GPS date rules; `test_populate_flowdir.py` covers the compass and
downhill-direction rules. Bare `python` on this machine is the Windows Store
stub — use the ArcGIS Pro interpreter path above.
