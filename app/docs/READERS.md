# Readers in v0.7.0

Everything runs on the Core I/O CPU: no GPU, no language model, no network. Measured
numbers are in `validation/READER_BENCHMARK.json`.

## 1. Which reader gets the photo

| Step | Evidence | Result |
|---|---|---|
| 1 | Graduation marks converging on one centre (no text recognition needed) | **dial reader** |
| 2 | Otherwise the display reader looks. Fields confirmed, not on a round face | **display reader** |
| 3 | Otherwise the dial reader looks too. It measures a numbered scale | **dial reader** |
| 4 | Display text was found | display fields, for review |
| 5 | Only a clear round rim | dial candidate, for review |
| 6 | None of these | `unreadable`: no value, no candidate, nothing drawn |

In the reviewed development photos no display showed graduation marks (step 1 never fired
on 192 display photos). An approved registry entry for the action skips this table.

## 2. Dial reader (unchanged from v0.6.0 except one refusal)

Rim → graduation marks (scale centre, viewing distortion, first/last mark) → printed
numbers and unit (two renderings of the dial) → scale fit → pointer over its whole length
→ value by interpolation → marked image.

New: a dial whose face says PHOTOHELIC, MAGNEHELIC, INCHES OF WATER or Dwyer is never
accepted. That family has its pivot far below the dial centre, two red set-point hands and
decimals without a leading zero; the reader misread such dials with confidence. They now
come out `needs_review` with that reason. A proper reader for them is the next one to build.

## 3. Display reader (new)

1. Text recognition on the whole frame finds where numbers are.
2. The numbered region is enlarged and read twice more: as photographed, and as a
   contrast-normalised single channel (helps dot-matrix LCDs).
3. Lines are cut into words; a number is never split at its decimal point; a number glued
   to its label or unit (`PV10.0C`, `=0.010PPB`) becomes its own token. Clock times, tag
   names and dates are not numbers.
4. A **field** is a number with the unit beside it (right of it, at the left of its row,
   below it, or attached) and the label at its left or above. Names such as *current*,
   *frequency*, *speed* supply A, Hz, rpm when the unit glyph was not recognised.
5. Only prominent values are kept (text at least 60 % as tall as the tallest value);
   bare single digits (keypad keys) are dropped.
6. **Accepted (`ok`) only if** every field was read identically by at least two of the three
   renderings, every field has a unit, and no unit was seen without its number. Anything
   else is `needs_review` with the fields as candidates.

What it does not do: seven-segment LED digits are often misread by the bundled text
recogniser; low-contrast dot-matrix LCDs photographed small or blurred are frequently not
found; it cannot know that a screen should show a field it did not find — unless the
action is commissioned.

## 4. Commissioning an action

```bash
bash GAUGES.sh propose --job JOB_ID            # or: --image FILE --action "NAME"
bash GAUGES.sh approve --proposal commissioning/NAME/proposal.json --by "Your Name"
bash GAUGES.sh type  --action "NAME" --instrument display --by "Your Name"   # reader only
bash GAUGES.sh scale --action "NAME" --min 0 --max 16 --unit bar --by "Your Name"
bash GAUGES.sh list | remove --action "NAME"
```

* **Display**: the proposal lists the fields read from a reference capture (label, unit,
  value). After approval exactly those fields must be read; a missing one makes the result
  `needs_review` and names it. Approved units and labels replace recognised ones; digits
  never come from the registry. If a proposed field has no unit, open `proposal.json`,
  type the unit, then approve.
* **Dial**: approved scale and unit; readings that contradict the approved range are
  flagged instead of accepted.
* Selectors: `--channel`, `--mission NAME` (the mission name inside the capture's group
  name, e.g. `MissionOc19labTest`), `--group-prefix`. Two approved entries matching one
  capture block that image.

## 5. What a result means

| status | published as |
|---|---|
| `ok` | `value` per field; a display may carry several readings (label, value, unit) |
| `needs_review` | `candidate_value` per field, with the reasons; never a `value` |
| `unreadable` | no number |

The confidence is an evidence score, not a probability. The original photo, its SHA-256,
timings, routing decision and reader versions are in the JSON.

## 6. Time and memory

Measured by you on the Core I/O with v0.6.0 (dial path): 48–57 s per photo, 35–39 s of it
text recognition, about 7.3 GiB memory left. In v0.7.0 a dial costs the same, a display
about the same (three recognition passes), and a photo that needs both readers about
twice that. If the first reader has used 90 s, the second is not started and what was found
is kept for review; the 240 s deadline per photo is unchanged. Check with
`bash READ_GAUGE_IMAGE.sh photos/*.jpg`. The worker still runs one
child per image on two cores at low priority, refuses to start below 2 GiB available and
stops the child below 1.5 GiB.
