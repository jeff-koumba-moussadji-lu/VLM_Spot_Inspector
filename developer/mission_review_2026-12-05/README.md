# Mission review, 5 Dec 2026 (OC-RBT671-02/07/13/16)

618 inspections from 26 Orbit sessions; 465 with a Spot CAM PTZ photo. Every photo was read with the robot's own
reader code, classical readers only (no model), as on a Core I/O shared with other extensions.

* `inventory.py`        lists the sessions (paths inside are those of the review machine)
* `run_reader.py`       reads every photo: `python run_reader.py <kit>/app <assets.csv> <out folder> [jobs]`
* `summarize.py`        status per instrument type of a run folder
* `display_truth.json`  values read by eye on 53 keypad screens (+ unsure and unreadable lists): the reference set
* `score_display.py`    scores a run against it (READ right / READ wrong / REVIEW / unreadable)
* `lcd_proto.py`        prototype: finds a lit keypad LCD and straightens it (works on 76 of 100 screens);
                        generic OCR could not read the dot-matrix digits from it (see the Project note)
* `make_table.py`       builds `sites/OC_TEST_ROBOTS_2026-12-05/assets.csv` from assets_3.csv
* `compare.py`          compares two runs photo by photo: `python3 compare.py <run A> <name> <run B> <name>`
* `score_keypad.py`     scores `gauge_reader/keypad.py` alone on the rpm/Hz screens: `python score_keypad.py <app> <run>`

Results (no model): dials 68 of 89 READ, all plausible on the photos; the 21 others mostly bad captures.
Keypad displays: 1.5.0 READ 9 (4 of them wrong: '480 V' from the danger sign, an extra status value);
1.6.0 with the new table: 6 READ, 0 wrong; the rest REVIEW or unreadable (dot-matrix digits).
Rotameters (16) and levels (9): only the model reads them.

## 1.4.2 against 1.6.1 (7 Dec 2026), all 465 photos, no model
Same photos, same table (`sites/EXAMPLE_OC19/assets.csv` = assets_3), `run_reader.py` with each version's `app/`:

| | READ | REVIEW | NO READING |
|---|---|---|---|
| 1.4.2 (pilot version) | 77 | 49 | 339 |
| 1.6.1 | 74 | 52 | 339 |

462 of 465 photos give the same status and the same values. The 3 others are keypads where 1.4.2 accepted
"480 V" read from the danger sign next to the screen (OCR114-7, OCR114-11 on 02-00; OCR282-1 on 16-00): 1.6.1 sends
them as REVIEW. With the new table (`OC_TEST_ROBOTS_2026-12-05`) the statuses are the same again; keypad values get
their names (Speed, Frequency, Current instead of "Display value 1" / "AUTOR").
Of the 339 NO READING, 251 are thermal and leak stops (no instrument, by the table). The 214 instrument photos:
dials 68/6/15, displays 6/46/48, rotameters 0/0/16, levels 0/0/9 (READ/REVIEW/NO READING). Rotameters and levels
are read only by the model; most keypads need it too. On the pilot (model running) 1.4.2 gave 70 READ, 95 REVIEW,
1 NO READING on 166 stops: the difference is the model's memory, not the version.

## 1.6.2: drive keypad reader (7 Dec 2026), all 465 photos, no model, new table
Photo status (READ / REVIEW / NO READING): 1.4.2 77/49/339, 1.6.1 74/52/339, 1.6.2 89/46/330. Only displays change:
1.4.2 9/43/48, 1.6.2 21/40/39. Dials 68/6/15, rotameters 0/0/16, levels 0/0/9 in every version.

The 156 values of the 53 keypad screens read by eye (`display_truth.json`), value by value:

| | READ right | READ wrong | REVIEW right | REVIEW wrong |
|---|---|---|---|---|
| 1.4.2 (OC19 table) | 16 | 4 | 28 | 36 |
| 1.6.1 (new table) | 17 | 3 | 25 | 24 |
| 1.6.2 (new table) | 67 | 1 | 18 | 32 |

1.4.2's wrong READs: 480 V from the danger sign (3 photos) and 76.9 % from the status line. 1.6.2's one: the current
of FB1A-OCR243-4-80RA, read 50.2 A 6 times of 6 with probability 0.90; the reference says 50.3 but the photo is too
blurred at that digit to decide (the reference was not changed). REVIEW values: far or tilted captures (about 120 to
190 px wide screens on 02-00) and screens of other layouts (% SP / mA, Allen-Bradley A / VDC / V), not handled by the
keypad reader. Speed of the keypad reader: about 0.5 s per screen on a PC.
