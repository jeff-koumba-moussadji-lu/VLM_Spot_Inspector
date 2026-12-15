# VLM_Spot_Inspector 1.6.8 — release notes (2026-12-13)

Final check before the fleet: every READ value of 614 photos (26 missions of 02-00, 07-00, 13-00, 16-00; the four
07-00 dryer runs of 10-11 Dec; the two 07-00 lab missions of 9 Dec) was looked at on the photo.
* **Packaging (15 Dec):** the package can now be built on Windows too (`windows\MAKE_PACKAGE.cmd <base> -Zip`),
  as well as on Linux. Both create the file list (`PACKAGE_FILES.sha256`) when the code comes straight from GitHub.
  The documentation is in `docs/`; old notes and test logs were removed from the repository. No change to the reader.
* **A value read on another, smaller scale is not accepted.** When the numbers read stop below 35 % of the top of
  the scale in the asset record, the reading goes to REVIEW (press_200_01, 9 Dec 19:41: the inner 0-14 bar ring of a
  0-200 psi gauge cut off at the bottom gave READ 7.13 psi; the gauge showed about 104).
* **A unit is not relabelled silently.** If the reader saw another unit and the printed scale does not confirm the
  record, the reading goes to REVIEW instead of taking the record's unit.
* **Asset table:** FB1A-PI243-2B/2C/3A/3B-40RB are 0-600 **kPa** gauges (outer 0-85 psi ring), not 0-600 psi; 13-00
  sent 550 and 543 as psi. FB1A-PI243-3B-40RA is a compound -100..150 kPa gauge like 3A-40RA.
* **Robots that never reach 2.1 GiB free** (more extensions than 07-00) start photos at 1.95 GiB after an hour of
  waiting (guard 1.5 + reader peak 0.42); a photo that still crosses the guard is read again later.
  (`worker.memory_gate`, `START_FALLBACK_GIB`; late retries queue at 1.95 GiB.)
* SUPPORT.ps1 saved with Windows line endings.
* Audit result: 162 READ dial values and 20 READ keypad screens. Wrong: the press_200_01 value (now REVIEW), two
  kPa gauges sent as psi (value right, unit fixed in the table), one keypad current 50.2 A where the blurred photo
  may show 50.3. Close-up vs wide shots of the same dryer gauges: mean difference 1.3 psi (45 pairs). Nothing
  else changed on the 614 photos.
* Tests: `tests/test_v168.py` (5), memory-gate tests in `test_v167.py`. Suite: 675 passed, the same 5 baseline
  failures.

---

# VLM_Spot_Inspector 1.6.7 — release notes (2026-12-13)

* **Dual-gauge panels: both gauges are found.** `guided.pick_rims` compares whole sets of similar-sized,
  non-overlapping rims (most rims first, then summed rank). Before, the best single circle was taken first and the
  others had to be 0.55 x its radius and outside it, so a large faint arc (the dryer dome) could hide the real
  gauges: on 07-00 the dryer's dual panels (`OCPB1A-PI212-*-30RC`) gave only one value or none on 4 of 25 photos
  (10-11 Dec). Offline with 1.6.7: 34 of 34 dual-panel photos of the four dryer runs read both gauges.
* Cross-check (same gauges, two independent photos: close-up RA/RB vs wide RC, 45 pairs): mean difference 1.3 psi,
  median 1.2, largest 4.5 psi on 0-200 psi gauges.
* No other change in results on the 465 PTZ photos of 26 missions (4 robots): one more READ (that same panel).
* Tests: `tests/test_v167.py` (3). Suite: 667 passed, the same 5 baseline failures.

---

# VLM_Spot_Inspector 1.6.6 — release notes (2026-12-10)

Checked on 26 missions of 4 robots (OC-RBT671-02-00 OC20-2 BCP, 07-00 OC19-2 OFA, 13-00 OC23 F42 PSSS UPW, OC19-1
IWS/UPW; 3-5 Dec): 618 inspections, 465 with a PTZ photo.
* **Thermal and acoustic stops are skipped everywhere, not only where the table says so.** A stop at which another
  extension stores a thermal (`spot-cam-ir-raw`, `thermal-inspection_...`) or acoustic (`Acoustic...`, LeakQ,
  Sorama) capture is that extension's inspection: its PTZ photo is the context picture. That held for all 248 such
  stops, including 3 named `OCR` (OCPB1A-OCR266-2-79RA, OCR420-1/2-70RA) whose PTZ photo shows a wall, a whole skid
  or a cut-off drive. The worker looks for the other captures of the same action (`Store.action_channels`); a queued
  photo waits 20 s so they are known. Only an explicit Orbit tag (`type=...`) on the inspection still asks for a
  reading.
* **Nothing is written to Orbit for a stop without an instrument** (asset table `none`, `TI`/`AI` names, thermal or
  acoustic stops): no card, no result file (before, a "No instrument" result was stored on the robot). RESULTS and
  STATUS list them as `SKIPPED` with the reason.
* Result offline (1.6.6, no model, as on a shared Core I/O): 152 acoustic stops have no PTZ photo and are not
  downloaded; 254 PTZ photos skipped (248 thermal/acoustic, 6 by the table) in 0.1 s each; 211 instruments read:
  89 READ, 46 REVIEW, 76 NO READING. The NO READINGs: 36 drive keypads photographed too far, blurred or behind
  glare (re-record closer), 16 rotameters and 9 level gauges (need the model, which a shared Core I/O cannot load),
  15 dials (scale or pointer not found).
* Includes 1.6.5. Tests: `tests/test_v166.py` (6); version test updated. Suite: 664 passed, the same 5 baseline
  failures.

---

# VLM_Spot_Inspector 1.6.5 — release notes (2026-12-10)

From OC-RBT671-07-00 on 1.6.4: `Mission_inspection_each` (9 Dec 22:29 UTC), the four OC19-2 OFA missions of 10 Dec
(Dryer 1, Compressor 2 and 3, HX 4), the overnight memory log and the queue (`support_..._20261210_064129.txt`).
* **Photos stopped by the memory guard are really read again.** 1.6.4 never retried them: the failed attempt's
  diagnostic was stored as the job's result, and only jobs without a result were retried (the late-retry fix of
  1.6.4 could therefore never run; its tests used a job without a result). The queue held 187 such photos after one
  attempt. Now a guard stop is retried, with no attempt limit, whenever 2.1 GiB are free, for 48 h after the photo was
  taken; at the first start of 1.6.5 the guard-stopped photos of the last 48 h are queued again. Deadline stops and
  interrupted reads keep their limits (2 at once, 6 in all). The retry scans every blocked photo, not only the
  newest 500 jobs (`Store.jobs_in_state`).
* **A guard stop is not a reader fault.** It no longer counts towards the 3 failures that stop the worker (the
  session restarted after 3 guard stops in a row), and low memory after a result no longer halts the worker.
* **The worker starts a photo only with 2.1 GiB free** (was 2.0): the 1.5 GiB guard (unchanged) + the reader's own
  peak (0.37-0.42 GiB, measured on these photos) + a margin. Memory log of 07-00: 0.9-1.1 GiB at the lowest while
  the robot walks, 2.2-2.5 GiB at rest. Photos wait during the walk and are read at rest; results reach the same run
  in Orbit later (late records are fetched, proven 23 Nov).
* **Only Spot CAM PTZ photos are read** (`gauge_reader.hints.INSTRUMENT_CHANNELS`). Acoustic stops store two images on
  other channels (`Acoustic-streaming-service_Soundsurface`, `Acoustic_measurements`) and 1.6.4 read both as displays
  ("42004 Hz", "dBZ SPL"; 102 images in the four OFA missions, 50-140 s each), which also used the Core I/O's quiet
  time; thermal images (`spot-cam-ir-raw`, `thermal-inspection_...`) were queued as unsupported files. Other channels
  are recorded as `skipped_not_instrument_camera` and never downloaded or read. `AI<n>` stops (acoustic) are `none`
  by name too.
* **SUPPORT never asks for the Core I/O password.** On 10 Dec a sudo prompt inside the captured output put typed text
  into the support file. SUPPORT (Linux, Windows) no longer opens a terminal and passes `NO_PROMPT=1`; `coreio.sh
  logs` uses `sudo -n`; Docker checks that need sudo are skipped with a note.
* Offline on the dryer mission's 6 dials the robot never reached: 4 read, 2 unreadable (the RB captures).
* Tests: `tests/test_v165.py` (11); two older tests changed to the new rules (`test_v1_hybrid` guard retry,
  `test_worker` post-result memory). Suite: 658 passed, the same 5 baseline failures.

---

# VLM_Spot_Inspector 1.6.4 — release notes (2026-12-09)

From the first install of 1.6.3 on OC-RBT671-07-00 (9 Dec, Windows, rear port) and its two missions
`Mission_inspection_each` 18:42 and 19:41 UTC (22 PTZ inspections each):
* **Late retries now run on a Core I/O shared with other extensions.** The robot posted results for only 7 and 6 of the
  22 inspections; the others were stopped while the Core I/O was busy and waited for a late retry that needed 3.0 GiB
  free, which this Core I/O never has (2.5 GiB at idle: hazard_detection 1.8 GiB, the Core I/O web server 0.75 GiB).
  `LATE_RETRY_MEMORY` = 2.0 GiB, the worker's own start headroom; the 1.5 GiB memory guard during a reading is
  unchanged. Photos already set aside on a robot are read again (up to 6 attempts in all) once it is quiet.
* **Keypad reader for rows that only list quantities.** `VFD*` and `HVAC*` list `speed;frequency;current` without
  fields, so 1.6.3 never used the keypad reader on 07-00's drives. Such rows now get the usual drive fields
  (Speed rpm 0-3600, Frequency Hz 0-60 one decimal, Current A 0-400 one decimal) (`hybrid.keypad_specs`).
* No more `tar: ... time stamp ... in the future` lines during the install (`tar -m`).
* Offline, the 44 photos of those two missions with 1.6.4: every inspection gets a reading (READ or REVIEW, NO READING
  for the rotameters, the lamps of the transfer switch and some dials); where the robot did post a result, 1.6.4 gives
  the same. Known wrong READ, not fixed: press_200_01 (19:41 mission) 7.13 psi, the gauge cut off at the bottom of
  the photo and its inner bar scale taken as psi (about 104 psi in the other mission).
* Tests: `tests/test_v162.py` class V164.

---

# VLM_Spot_Inspector 1.6.3 — release notes (2026-12-09)

* **No table question for technicians.** `sites/DEFAULT` names the package's asset table; INSTALL_ALL (Linux and
  Windows) puts it on every robot without asking and prints `Asset table: sites/<name>/assets.csv (the package's
  table)`. Without `sites/DEFAULT` the old choice is asked. CHECK_PACKAGE checks that `sites/DEFAULT` names a real
  table. Install test I.
* **One table for every site: `sites/ALL_SITES/assets.csv`** (was `sites/OC_TEST_ROBOTS_2026-12-05`, same 787 rows):
  OCPB1A, OCBC1, OC33, FB1A, SS6, F28, D1X3A, the keypad fields of 86 drive screens and 24 patterns. It contains every
  row of assets_3 (OC19, now `developer/tables/assets_3_OC19_2026-12-04.csv`) and of the 22 Nov table unchanged. The
  re-record list and the Orbit tags list moved with it. `sites/EXAMPLE_OC19` removed (subset).
* **`developer/merge_tables.py`**: merges other tables into ALL_SITES; stops and lists every asset listed differently
  in two tables (conflict), fills values missing in one table, warns when a pattern covers an exact row of another
  type; writes only with `--write`, keeping `<file>.before_merge`.
* Reader identical to 1.6.2 (only the version string).

---

# VLM_Spot_Inspector 1.6.2 — release notes (2026-12-07)

## What 1.6.2 is
* 1.6.1 plus a reader for drive keypad screens. Dials, flow tubes, levels, lamps and other displays read as in 1.6.1.
* **Drive keypads** (`gauge_reader/keypad.py`), used when the asset table lists the screen's speed in rpm and frequency
  in Hz (e.g. `sites/OC_TEST_ROBOTS_2026-12-05`): the lit LCD is found and straightened, its big rows are found and
  each split at the units column; each number is read 6 times (3 views x 2 crops, digit-only recogniser), each unit
  with the full recogniser. READ only when checked: speed and frequency must agree with an AC motor (rpm / Hz =
  60, 30, 20 or 15 less at most 3.5 % slip, or both 0); current only on such a screen, 5 of 6 reads alike with a
  recogniser probability of at least 0.7, with the listed decimals, and 0 on a stopped drive; every value inside
  its listed range. A frequency missing its decimal point gets the listed decimals only when the motor check then
  holds. Everything else: REVIEW with its values. A fully confirmed screen does not wait for the model; a partly
  confirmed one goes to the model with these values. About 0.5 s per screen on a PC.
* **Each display value keeps its own status** (`gauge_adapter._display_row`): a screen with speed and frequency
  confirmed and current not is REVIEW, and Orbit receives speed and frequency as READ, current as REVIEW.
* **480 V from the danger sign** is now REVIEW in every value, also inside a photo already REVIEW for another
  reason (before, the value could stay accepted inside a REVIEW photo).
* Results, 465 photos of OC-RBT671-02/07/13/16 (5 Dec), no model: displays READ 6 -> 21, NO READING 48 -> 39;
  dials, flow tubes, levels unchanged. On the 53 keypad screens read by eye (156 values): READ and right 17 -> 67.
  One value is disputed: FB1A-OCR243-4-80RA current, 50.2 A read 6 times of 6, 50.3 in the reference made by eye;
  the photo is too blurred at that digit to decide. Details: `developer/mission_review_2026-12-05/README.md`.
* Tests: `tests/test_v162.py` (19 cases).

---

# VLM_Spot_Inspector 1.6.1 — release notes (2026-12-07)

## What 1.6.1 is
* 1.6.0 with one installer fix; reading is unchanged (same reader code as 1.6.0).
* **ROLLBACK keeps its target when the same version is installed again.** 1.6.0 kept one previous version and
  replaced it at every install: a second run of INSTALL_ALL (for example after a run stopped at the libraries step)
  put the copy being reinstalled into `previous` and lost the older version (1.4.2 on the pilot robot).
  `service/coreio.sh` `keep_previous` now keeps the installed version only when it differs from the new one; the
  same version again leaves `previous` as it is (message `Installing 1.6.1 again; ROLLBACK still goes back to ...`).
  An installed copy without a VERSION file (an install cut short) never replaces `previous` either. A robot with
  nothing older keeps a copy as before. Tests: `tests/test_v161.py` (6 cases).

---

# VLM_Spot_Inspector 1.6.0 — release notes (2026-12-05)

## What 1.6.0 is
* 1.5.0 plus one reader change and the technician installer. Reading itself is unchanged (no change to how a
  dial, display or other instrument is read). Not included: the two-ring dial change of `dev` (1.5.1), never run on a robot.
* **Photos are no longer dropped when the Core I/O is busy.** On a Core I/O that also runs other extensions
  (hazard_detection, network-daq, SensorPointing, wifi_mission_mapper ...), a reading can be stopped by the memory
  guard (less than 1.5 GiB free) or by its time limit while the robot walks. 1.5.0 tried such a photo twice and then
  gave up: no Key Results for it (4 Dec, OC-RBT671-07-00: 12 of 22 inspections). 1.6.0 reads it again later, at least
  10 minutes after its last attempt and only when 3 GiB are free (usually once the mission is over), up to 6 attempts
  in total (`service.py`: `LATE_RETRY_LIMIT`, `LATE_RETRY_AFTER`, `LATE_RETRY_MEMORY`). Its Key Results then reach
  Orbit late. Photos cut off by a power loss keep the old rule (2 attempts).
* **No 45 s wait per photo for a model that cannot fit.** With less than about 4.4 GiB free the model cannot start.
  After two photos in a row waited for it in vain, later photos skip the wait for 30 minutes (then it checks
  again; `vlm.py`: `NO_ROOM_RECHECK`, file `no_room.json`). Readings get through faster on a busy Core I/O.
* **Memory log**: the reader writes one line a minute (UTC time, free GiB, load) to
  `/data/home/spot/autowalk-ai-data/memory.csv` (kept under about 4 MB).
* CHECK lists the other containers with their memory and CPU. SUPPORT adds a MEMORY section: memory now,
  containers, lowest and average free memory per hour over 48 h, photos not read yet by reason.
* **Displays: no wrong value READ** (review of the 5 Dec missions of OC-RBT671-02/07/13/16, 465 photos):
  * a screen reading that is only a mains voltage (480 V ...) is REVIEW: it was the danger sign next to the
    drive keypad on 3 photos;
  * when the asset table lists a screen's fields, a value is no longer called missing because OCR garbled its
    label ("AUTOR 2930 rpm"); the listed fields decide;
  * "Vlts" (Allen-Bradley keypads) is read as V.
* **Site table `sites/OC_TEST_ROBOTS_2026-12-05/assets.csv`**: assets_3 plus the fields of every drive keypad
  (Speed rpm, Frequency Hz, Current A, with ranges and decimals; % SP / A / mA on six OCR266 screens;
  Allen-Bradley Amps / Bus VDC / Out Vlts) and 22 new rows. Numbers on signs or the keypad's status line are left
  out, and each value is named. `RERECORD_2026-12-05.csv` lists 47 inspections whose photo cannot be read
  (wrong aim, out of focus, dark screen, instrument too small).
* Never lowered: the 1.5 GiB memory guard. On a shared Core I/O the reader is the one that waits, so the other
  extensions are never pushed out of memory.
* Installer: `INSTALL_ALL` (one command, password typed once, Windows and Linux), Spot's rear ethernet port as
  choice 1, base copy that resumes and only sends missing files, base files in parts accepted.
* **One package.** The technicians get one zip (`VLM_Spot_Inspector_1.6.0_FULL.zip`) with everything inside: scripts,
  the base (`VLM_Spot_Inspector_BASE/`), site tables, the re-record list, README and `TEST_BEFORE_HANDOUT.md`.
  `linux/MAKE_PACKAGE.sh` builds it on the NUC from the base exported from the OC19 pilot robot. INSTALL_ALL and
  INSTALL_BASE use the base inside the package by default.
* **CHECK_PACKAGE** (Windows and Linux, no robot needed): every kit file against `PACKAGE_FILES.sha256`; every base
  file (whole or in parts) against `SHA256SUMS` and against the checksums of the 2 Dec pilot export
  (`tools/base_expected.sha256`); OneDrive online-only and empty files; the site tables; ssh/scp/sftp. Ends with
  `PACKAGE OK`, `PACKAGE OK FOR UPDATES ONLY` (no base inside) or `PACKAGE NOT READY`.
* **Base files opened, not only compared** (`tools/check_base_files.py`, run by MAKE_PACKAGE and
  `CHECK_PACKAGE.sh --deep`): the whole gzip stream of the Docker image; manifest, image tag and config; every layer
  against the image's own `rootfs.diff_ids` (what `docker load` checks); the image id against `BASE_INFO.txt`
  written on the pilot robot; each GGUF model header and length. A file cut before its checksum list was written is
  found. The result is recorded in `VLM_Spot_Inspector_BASE/BASE_CHECKED.txt`.
* **One folder, several robots.** Every robot is 10.0.0.3 on the rear port: the shared SSH connection is closed
  before each install connects (Linux), a dead link is noticed in about a minute (`ServerAliveInterval`), and Enter
  at `Use the saved robot` on another robot stops at once with `... is not the saved robot ...` instead of
  "password not accepted".

---

# VLM_Spot_Inspector 1.5.0 — release notes (2026-11-29)

> Repository layout since V1: one folder for both editions (`windows/`, `linux/`, shared `app/`); technicians
> download branch `main` (Code → Download ZIP). The two-zip editions described below are the same files.

## What 1.5.0 is
* **Reader = 1.4.2, unchanged.** In the program only the version number changed (`VERSION`,
  `mission_inspection/__init__.py`, `hybrid.VERSION`, the version test, the two checksum lists) and the
  product name in three text strings (see "Name").
* 1.4.2 is the version run on the robot for the OC19 pilot (26 Nov 2026, run before the demo).
* 1.4.3 (two-ring "swap_ring" dial change) was built after that run and **never ran on a robot**. It is not in 1.5.0.
  It is kept in its own folder for V1.1.

## Name
* The product is called **VLM_Spot_Inspector** (it was Spot Gauge AI). The package, the scripts, the guides,
  the `STATUS` header, the footer of the reading card and the `deployment` label in the result JSON use the new name.
  The base folder on OneDrive is `VLM_Spot_Inspector_BASE`.
* Unchanged on purpose, because the robot, Orbit and the data team depend on them: the Orbit channels
  `project-gauge-ai/...`, the Key Results heading "Gauge AI", the containers `spot-gauge-ai` and `gauge-ai-vlm`,
  and the folder `/data/home/spot/gauge-ai` on the Core I/O. A robot that runs 1.4.2 upgrades in place.
* This package replaces the two zips named `Spot_Gauge_AI_v1.5.0_*`. Same reader, same version number; the files
  that carry the name differ, so the checksums differ.

## New in the package (no reading change)
* Two editions with the same `app/`: **Linux** (`*.sh`) and **Windows** (`*.cmd` → PowerShell; uses the
  OpenSSH client and `tar.exe` built into Windows 10/11).
* `CONFIGURE`: per-robot connection (payload network 192.168.50.5:22, robot Wi-Fi 192.168.80.3:20022, or the
  robot's site IP :20022), robot and site labels, per-folder SSH host keys, optional login key. No password stored.
* `CHECK`: pre-install check on the Core I/O (/data, free space, memory, Python, Docker root, nvidia runtime,
  base image, model files and checksums, payload credential, robot API reachable, installed version, asset table).
* `INSTALL_BASE`: installs the Docker image `inspection-qwen:xavier-r35.4.1-coreio2` and the Qwen3-VL 4B/2B
  model files from the base folder (OneDrive), with SHA256 checks on the computer and on the Core I/O.
* `EXPORT_BASE`: makes that base folder from a robot that has it.
* `INSTALL`: copies the kit as one archive (scp) instead of a tar pipe, so it works the same from Windows.
  The Core I/O side (`app/service/coreio.sh install`) is the 1.4.2 installer, unchanged.
* `ROLLBACK`, `SUPPORT`; `ASSET_TABLE` uploads by scp.
* `sites/TEMPLATE/assets.csv` and `sites/EXAMPLE_OC19/` (OC19 table + Orbit tags list).

## How it was checked before release
* Program test suite (same as 1.4.2 plus the version test).
* The new scripts ran end-to-end against a stand-in Core I/O (local SSH server, `/data` volume, Docker stubbed):
  CHECK, INSTALL_BASE (upload, checksum, load, place, verify; second run skips), INSTALL up to the library step
  (the stand-in is x86, the bundled libraries are ARM64-only, so the real install stops there by design),
  ASSET_TABLE, STATUS, EXPORT_BASE, ROLLBACK, SUPPORT. Windows scripts ran under PowerShell 7 on Linux against
  the same stand-in; `.cmd` wrappers and Windows PowerShell 5.1 were not run.
* **Not yet done: one clean install on a real robot that never had the kit.** Do this first, before rollout.

## Results of the reader (1.4.2) on the robot, OC19 pilot 26 Nov 2026
166 inspection stops: 70 READ, 95 REVIEW, 1 NO READING; every stop with an instrument got Key Results.

## Known limits (unchanged from 1.4.2)
* Wrong READ seen: `Temp_ashcroft_05` (422 °F, true about 95 °F); `parker_press_05` (no second-scale value).
* Weak, reported as REVIEW: Fisher pressure gauges (`fisher_press_03/04` ranges unknown), `ashcroft_dp`
  (0.5–0.8 read vs about 0), `king_flow` (4–5 vs about 17 SCFH), `ge_hygropro_02/09`, angled thermometers.
* Flow tubes (rotameters), levels and lamps are read by the local model only and are always REVIEW.
* Readings arrive a few minutes after the photo (background processing); with the 2B model a display can take
  1–2 minutes.
* The 4B model is only used with about 7.3 GiB free memory; on the pilot robot (about 5 GiB free idle) the 2B is used.
* Offline replay does not reproduce the robot's pointer search exactly (Temp_ashcroft_08: robot 75.1, replay 352);
  accuracy changes must be validated on a robot.
* Wi-Fi dropout during a mission: designed to sync later; an actual dropout was not tested.
