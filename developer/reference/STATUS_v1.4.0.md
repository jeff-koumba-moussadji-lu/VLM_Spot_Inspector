# Spot Gauge AI 1.4.0 — status, 2026-11-24

> This page was written when the product was called Spot Gauge AI. It is now VLM_Spot_Inspector; the content is unchanged.

Built from 1.3.0 (zip 9bddedae…, the version from the asset-table chat) with 1.2.4's Orbit Key Results record
merged in. **Not yet run on the robot.** 743 automated tests pass (Spot SDK 5.1.1, x86), none skipped.

## The pipeline
Normal missions; the robot never stops for a reading. Each photo is read on the Core I/O afterwards and four
records are stored on the same inspection: card, reading, result JSON, and **Orbit Key Results** (proven form,
23 Nov). The live service (robot waits) stays off unless `"live_service": true`.

## What changed
1. **Key Results carry every value** (READ and REVIEW) under "Gauge AI", plus **Reading status 2/1/0**
   (READ/REVIEW/NO READING). Stops with no instrument get none. When the photo shows another kind of
   instrument than the label says (a sign where a gauge belongs), only the status is sent, no number.
   Two values with one name: the READ one keeps the name.
2. **Labels, strongest first:** metadata tags (`type=`, `range=`, `unit=`, `count=`, `field=`) > asset table >
   Asset ID > inspection name > photo alone. Nothing is required; bad labels are ignored and named on the card.
3. **Asset table:** name patterns (`Temp_ashcroft_*`) and a `fields` column (`Dew Point:°C:-110:20`).
   For displays only the listed values are reported, under the listed names and units.
4. **Range check:** a value outside the labelled range is never READ. On a display, a lost minus sign
   (dew point −68.4 read as 68.4) or a lost decimal point (Rosemount 110.0 read as 1100) is restored, as REVIEW.
5. **Stray numbers left out:** a lone digit without a unit, or a REVIEW value repeating the name of a READ value
   ("Temperature 4" beside "Temperature 65.4 °F", 23 Nov PTZ-5, now READ).
6. **Bimetal thermometers:** the reader locked on the broad counterweight (Temp_ashcroft read 358 °F for ~80 °F,
   494 °F for ~220 °F). It now looks for the thin tip on the far side of the hub when the chosen part is broad.

## Measured (replay of the two 24 Nov runs, 58 photos, with the robot's recorded model answers)
47 values whose true reading is clear in the photo:

| | READ right | READ wrong | REVIEW right | REVIEW wrong |
|---|---|---|---|---|
| 1.3.0 + labels | 22 | 5 (3 wrong values, 2 in bar where psi labelled) | 12 | 8 |
| 1.4.0, no labels | 23 | 4 | 14 | 6 |
| **1.4.0 + labels** | **29** | **0** | 14 | 4 |

Not scored (truth not clear from the photo): Fisher regulator gauges, Sahara purge flow (pointer below the
scale), rotameters, transfer-switch lamps, three oblique thermometers (03, 06, 11: REVIEW, values doubtful).
Still REVIEW and wrong: three Mid-West PSID gauges at rest near 0 (read −1.1, 1.8, 3), one Rosemount (12.15 for 121.5).

## Labels for the OC19 pilot
`assets.csv` = the 742 site rows from 1.3.0 + 21 pattern rows covering all 166 OC19_Pilot stops (and the
22 of Mission_inspection_each). Rows marked "check on site" need a person: Fisher range, rotameter units, Sahara scale.

## 1.4.1 (2026-11-24 evening)
- Flow tubes (rotameters): the listed unit tells the local model which of the two scales to read, and is reported
  (ki_flow and king_flow: SCFH).
- `name:unit:low:high:below=0` in the table's fields (or a `field=` tag): a pointer below the printed start is
  reported as that value (Sahara purge flow: below 200 SCFM = inactive, reported as 0).
- Table: fisher_press_01 0–60 psi and fisher_press_02 0–160 psi get their own rows. 745 tests pass.

## 1.4.2 (2026-11-25), from the two Mission_inspection_each runs on 1.4.1
- Rosemount: `decimals=1` takes the screen's digits and places the point (OCR 1212 / model 12.12 → 121.2, READ when both agree on the digits).
- A restored minus sign is printed on the card and in RESULTS too (−69.8, not 69.8).
- Units written in the table/tags are kept as written (SCFM/SCFH were shown as CFM).
- A dial read on its bar/kPa ring is converted to the listed psi (Fisher 3 bar → 43.5 psi, REVIEW).
- `other=factor`: a flow tube read on its second scale is converted (KI 300 LPH → 10.6 SCFH).
- Mid-West and Ashcroft differential gauges resting below zero are reported as 0 (`below=0`).
- The local model is told to read the thin end of pointers with a counterweight (Temp_ashcroft_01 read 350 for ~78 °F
  when the gauge reader did not find the pointer; the face circle was misplaced). Not provable offline: watch the next run.
- Replay of both runs: 15 of 22 inspections READ and right; the rest REVIEW. 750 tests pass.
