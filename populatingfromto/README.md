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
FromStatus, ToStatus, MainStatus, StartNearest, StartDist, EndNearest,
EndDist`

Distances are printed at `%.6f` so coincidence noise (~1e-7 ft) is clearly
separated from real gaps (>= 3 ft). Per-end statuses are `write`, `matches`,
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

## Tests

```powershell
& $py .\test_populate_from_to.py
```

Pure-Python checks for the matching, blank handling, per-end planning and
endpoint selection; `arcpy` is stubbed in memory so ArcGIS Pro is not
needed. Bare `python` on this machine is the Windows Store stub — use the
ArcGIS Pro interpreter path above.
