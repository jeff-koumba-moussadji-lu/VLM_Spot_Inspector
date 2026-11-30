# Spot Gauge AI 1.4.2 — start here

> This page was written when the product was called Spot Gauge AI. It is now VLM_Spot_Inspector; the content is unchanged.

Reads the instruments in Autowalk inspection photos on the Core I/O and stores the result on the
same inspection, so it shows up in Orbit next to the original photo, **with every value as an Orbit Key Result**.

The robot does its inspections as usual and **never stops for a reading**: each photo is read afterwards, in
the background, and the results reach Orbit a few minutes later (also if the robot was offline in between).

Nothing changes for technicians: they run or schedule missions from Orbit as usual.
Nobody needs to be connected to the Core I/O. The reader starts by itself every time the robot powers up.

## 1. Install or upgrade (about 5 minutes)

The same command installs a new robot and upgrades one that runs 1.0.0, 1.0.1, 1.1.0, 1.1.1, 1.2.0, 1.2.1, 1.2.2, 1.2.3, 1.2.4, 1.3.0, 1.4.0 or 1.4.1. Settings, the queue and
earlier results are kept; the previous program is kept in `/data/home/spot/gauge-ai/previous`.

On the NUC, in this folder:

```
bash INSTALL.sh
```

It copies the kit to the Core I/O, installs the bundled libraries (no internet needed), and creates
the boot service. It asks for the Core I/O `sudo` password once. No robot password is asked:
the service logs in to Spot with the Core I/O's own payload credential.

When it prints `INSTALLED`, you can disconnect. A line `ERRO[0002] error waiting for container` in step 6
comes from Docker during the installer's short self-check and can be ignored (seen on the 1.0.1 install).

## 2. Check it

```
bash STATUS.sh
```

| STATUS says | Meaning | What to do |
|---|---|---|
| `RUNNING since …` | Connected to Spot, waiting for inspection photos | Nothing |
| `WAITING FOR THE ROBOT` | Spot is off or not reachable | Nothing; it connects by itself |
| `RESTARTING in … s` | A session ended (robot rebooted, network dropped); it is retrying | Nothing; if it stays, run `bash LOGS.sh` |
| `NEEDS A ROBOT LOGIN` | The robot did not accept the payload credential | Run `bash SAVE_ROBOT_ACCOUNT.sh` once, then `bash RESTART.sh` |
| `STOPPED` | Someone ran STOP, or the service is not installed | `bash START.sh` or `bash INSTALL.sh` |

## 3. Run a mission from Orbit

Use your normal missions; nothing in them changes. For every inspection photo the robot stores four extra
items on the same inspection, which Orbit picks up:

1. **Reading card** (`project-gauge-ai/marked-image`): the photo with the reading marks, and under it
   the reading, unit, status (READ / REVIEW / NO READING), inference time, asset, method and mission.
2. **Result JSON** (`project-gauge-ai/result-json`): everything the reader measured.
3. **Reading** (`project-gauge-ai/reading`): the same result as metadata, starting with a short summary.
4. **Key Results** (`project-gauge-ai/key-results`): shown by Orbit in the inspection's **Key Results** panel
   under the heading "Gauge AI": every value (name, number, unit), READ or REVIEW, plus **Reading status**:
   **2 = READ, 1 = REVIEW, 0 = NO READING**. A stop with no instrument (thermal stop) gets none.

`bash RESULTS.sh` lists the latest readings without opening Orbit; `bash STATUS.sh` counts the Key Results.

**READ** means two independent pieces of evidence agree (for example the needle geometry and the
printed scale, or OCR and the local model). **REVIEW** means a value was found but could not be confirmed:
often right, sometimes not. **NO READING** means nothing reliable was found (camera missed the instrument,
blurred photo...).

**For the data team (Seeq):** pull `keyResults` per capture with Orbit's API (`GET /api/v0/run_captures`,
read-only token) or the "action completed" webhook. Suggested rule: trend all values, alert only when
Reading status = 2. Series names stay the same run after run (Pressure, Temperature, Dew Point ...).

## 4. Tell the reader what it is looking at (raises accuracy)

**Nothing here is required.** Without any of it the reader works from the photo alone, as before. When
several sources are present the strongest wins: **metadata tags > asset table > Asset ID > inspection name >
photo**. A tag or row that cannot be understood is ignored and named in the card's notes.

**Metadata tags (1.4.0), on the inspection in Orbit or on the tablet, one tag each:**

| Tag | Example | Meaning |
|---|---|---|
| `type=` | `type=dial`, `type=display`, `type=photohelic`, `type=rotameter`, `type=level`, `type=lamp`, `type=none` | what the photo shows (`none` = no instrument: not read) |
| `range=` | `range=0-200`, `range=-30-60` | full printed scale (dials); for a display: the value can only be in this range |
| `unit=` | `unit=psi` | unit to report |
| `count=` | `count=2` | gauges in one photo |
| `field=` | `field=Dew Point:°C:-110:20` (one tag per value) | a display value to report: name, unit, optional range. Only listed values are reported |

Ordinary words in the tags (`PSI`, `Temperature`) keep working as before. See `TAGS.md`.

**From the inspection names (automatic, 1.3.0).** Your missions name inspections with instrument letters,
and the reader now uses them:

| Inspection name contains | The reader | Example |
|---|---|---|
| `PI` + number | reads an analog gauge | `OCPB1A-PI242-5-10RA`, `FB1A-PI37%HCL-CDM-1RA` |
| `TI` + number | **skips the photo**: thermal-camera stop, no instrument, nothing read, model not started | `OC33-TI126-1-00RA` |
| `OCR` + number, `CG…` (ChemGuard) | reads a display | `OC33-OCR117-5-00RA` |
| `FI` + number / `LI` + number | flow meter / level (local model, always REVIEW) | `FB1A-FI243-3-40RA` |
| `PIVFN` / `LIGHTS STATUS` | Photohelic / lamps | `F28-PIVFN158-RC2RA.PHOTOHELIC` |

Plant equipment tags in the Asset ID (`OCBC1-AFD111-1-00`) are no longer read as scales.

**The asset table (once, optional): ranges, units, exceptions.** A gauge reading without a unit is never
marked READ, and a two-gauge panel is read as one unless told. The table gives each inspection its range,
unit and gauge count:

1. Open `ASSET_REVIEW.html` (sent separately; it has your mission photos). Gauges come pre-filled with the
   reader's own suggestion; check each against its photo and press **Correct**. Then **Export assets.csv**.
   For the OC19 pilot, `assets.csv` comes ready with this kit's delivery (all 166 stops, by name pattern).
2. On the NUC:  `bash ASSET_TABLE.sh ~/Downloads/assets.csv`
3. `bash STATUS.sh` shows a line `Assets  N inspections in the table` (and any refused row).

The table is read again whenever it changes; no restart. It lives in `/data/home/spot/autowalk-ai-data/assets.csv`
(kept by upgrades; the previous one is `assets.csv.previous`). A row can also say an inspection has **no instrument**.

New in 1.4.0: a name ending in `*` covers every inspection that starts with it (`Temp_ashcroft_*`), and an optional
`fields` column lists the values a display should report (`Dew Point:°C:-110:20 | Pressure:psig:0:250`). A value
outside its range is never READ; on a display a lost minus sign or decimal point is restored, as REVIEW.

Instrument-style Asset IDs still work and win over everything else:

| Asset ID | The reader understands |
|---|---|
| `GRE_ASH_0-160` | one analog gauge, scale 0–160 (unit from the catalog: psi) |
| `2GRE_ASH_0-200` or `ASHCROFT2_200PSI` | two gauges in the photo, scale to 200 psi; both are read |
| `ASHCROFT_50-550F` | one gauge, 50–550 °F (give both ends when you can) |
| `OCR_VFD_ABB550`, `HYGROPRO_DIGITAL_DISPLAY…` | a digital display |
| `GRE_DWY_0-1` | Photohelic / Magnehelic |

## 5. Switch it off, on, or remove it

```
bash STOP.sh        # off; stays off after reboots until START
bash START.sh       # on again
bash UNINSTALL.sh   # removes the boot service; photos and results are kept
```

Stopping the reader changes nothing else on the robot. Missions and Orbit keep working without it.

## 6. Test the live service without the tablet (1.2.1+; off by default since 1.3.0)

Since 1.3.0 the live service only starts when `"live_service": true` is in the service config, because Spot
waits at every inspection that calls it. The photo pipeline (cards, readings, metadata) does not need it.
When the tablet cannot save a new action, test the live service directly. On the NUC:

1. With the tablet, drive the robot in front of a display and point the Spot CAM PTZ at it.
2. Run:
   ```
   bash LIVE_TEST.sh      # asks for the Spot robot account (e.g. spotadmin); nothing is stored
   ```
   It sends Spot the same capture a saved inspection would (PTZ photo + spot-gauge-ai-reader),
   follows Spot's status of it, and prints: when Spot considered the photo acquired, when our
   service answered and with which key results, and a VERDICT on whether a mission inspection
   with this service would let the robot walk on.
3. Send me the whole output, and a screenshot from Orbit if a "Gauge AI live test" entry appears.

## 7. Version 1.2.0: Key Results in Orbit (history; the live service is off by default since 1.3.0)

1.2.0 keeps everything 1.1.1 does (the card on every inspection) and adds a **live reading service**
that Spot can call at an inspection, the way it calls Orbit's own thermal inspection. Its answer
carries the values as Orbit Key Results, so other teams can pull them from Orbit's API.

The service registers with the robot as **`spot-gauge-ai-reader`**, model **`gauge-reading`**,
on Core I/O port 21600 (a port Boston Dynamics opens for payloads; robot to Core I/O only).

1. Install and check:
   ```
   bash INSTALL.sh
   bash STATUS.sh     # must say: Spot Gauge AI 1.2.0 ... RUNNING
                      # and:      Live  registered as spot-gauge-ai-reader on port 21600 | robot reaches it: yes
   ```
2. On the tablet (Settings > Actions > Create New Action), make a new inspection action that
   uses the Network Compute Bridge model **gauge-reading** of **spot-gauge-ai-reader**, with the
   Spot CAM PTZ as its image. If the action offers a choice about waiting for processing, choose
   not to wait.
3. Make a **copy** of your mission and use the new action for **one** display (e.g. Inspection3),
   aimed as before. Leave the original mission unchanged.
4. Run the copy once. Note how long the robot stays at that inspection compared with the others.
5. Send me: `bash STATUS.sh`, `bash RESULTS.sh`, a screenshot of that inspection's right-hand panel
   in Orbit (does **Key Results** appear?), and the Orbit export of the run.

If the live service cannot start, STATUS says why; the photo pipeline and the cards are not affected.

## 8. Measuring accuracy on your reviewed photos (RTX 5090)

See `bench/RUN_BENCH.md`. It runs this same reader on the 1,636 reviewed photos with the robot's model
files and prints accuracy per instrument type. It does not touch the robot.

## Where things are on the Core I/O

| | |
|---|---|
| Program | `/data/home/spot/gauge-ai/app` (previous version in `/data/home/spot/gauge-ai/previous`) |
| Settings | `/data/home/spot/gauge-ai/config/` |
| Photos, queue, results, logs | `/data/home/spot/autowalk-ai-data` |
| Boot service | Docker container `spot-gauge-ai`, restart policy `unless-stopped` |
| Local model | Docker container `gauge-ai-vlm`, exists only while a photo needs it |

Everything is on `/data`, which is the part of the Core I/O that survives a power cycle.

`COREIO=spot@<address> bash STATUS.sh` uses another Core I/O address (default `spot@192.168.50.5`).
