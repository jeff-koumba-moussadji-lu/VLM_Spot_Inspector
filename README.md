# VLM Spot Inspector

Gauge and display reading for Boston Dynamics Spot.

Spot photographs instruments with its PTZ camera during Autowalk missions. VLM Spot Inspector runs on the CORE I/O, reads each photo (dial gauges, drive keypads, digital displays) and posts the value back to the same inspection in Orbit as Key Results. It uses classical computer vision, and a local vision-language model (Qwen3-VL) when the CORE I/O has enough free memory.

The reader starts automatically at boot and runs unattended. It does not change the mission, does not slow Spot down, and needs no internet connection.

## Download the package

**`VLM_Spot_Inspector_1.6.8_FULL.zip`** (about 10 GB) on OneDrive: *add the link here*

This is the only file needed to install a robot. It contains the scripts, the reader, the asset table and the base (Docker image and model files). The base is too large for GitHub, so this repository holds everything except the base; see [section 8](#8-building-the-package-developers-only) to build the package from it.

## Contents

1. [How it works](#1-how-it-works)
2. [Requirements](#2-requirements)
3. [Installation](#3-installation)
4. [Checking the results](#4-checking-the-results)
5. [Commands](#5-commands)
6. [Asset table and Orbit tags](#6-asset-table-and-orbit-tags)
7. [Accuracy and limits](#7-accuracy-and-limits)
8. [Building the package (developers only)](#8-building-the-package-developers-only)
9. [Troubleshooting](#9-troubleshooting)
10. [Security and data](#10-security-and-data)

## 1. How it works

```mermaid
flowchart LR
    subgraph Spot
        PTZ["Spot CAM PTZ<br/>inspection photos"]
        subgraph CORE["CORE I/O"]
            READER["spot-gauge-ai container"]
            DATA[("/data/home/spot")]
        end
    end
    PTZ --> READER
    READER --> DATA
    READER -- "reading card + Key Results" --> ORBIT["Orbit<br/>same inspection"]
```

For each new PTZ photo the reader:

1. **Identifies the instrument** from, in order: Orbit tags on the inspection, the asset table, the inspection name (`PI` pressure gauge, `TI` thermal stop, `AI` acoustic stop), and the photo itself.
2. **Skips stops that are not instrument readings.** If another extension takes a thermal or acoustic capture at the same stop, the PTZ photo is only context and nothing is sent to Orbit. Photos from other cameras are never read.
3. **Reads the value.** Dials from the needle angle and the printed scale (two values for twin-gauge panels). Drive keypads row by row, with speed and frequency checked against each other. Displays with text recognition. Flow tubes, level gauges and unusual screens need the model.
4. **Checks it** against the instrument's range, unit and scale, and gives a status:

| Status | Meaning | Reading status in Orbit |
|---|---|---|
| READ | Value found and confirmed | 2 |
| REVIEW | Value found but not confirmed; usually right, check the photo | 1 |
| NO READING | Nothing reliable: instrument not in frame, blurred, glare, or needs the model | 0 |
| SKIPPED | Not an instrument stop | nothing sent |

Each instrument inspection in Orbit gets a reading card (the photo with needle and numbers marked) and Key Results: every value with its name and unit, plus `Reading status`. Use only status 2 for alarms and reports.

**Sharing the CORE I/O.** Most robots also run other extensions (hazard detection, network logger, Wi-Fi mapper). They stay on, and the reader works around them:

- It starts a photo only with 2.1 GB of memory free (1.95 GB if the robot never reaches 2.1 GB within an hour).
- It stops a reading if free memory falls below 1.5 GB and tries that photo again later, for up to two days.
- While Spot walks, photos usually wait and are read once it is back at rest. Results still land on the same run, typically 15 to 30 minutes after the mission ends.
- The model needs about 4.4 GB free, which shared robots rarely have. Dials and keypads read well without it; flow tubes and level gauges return NO READING.

## 2. Requirements

| Item | Notes |
|---|---|
| Spot with CORE I/O and Spot CAM PTZ | About 25 GB free on the CORE I/O `/data` for the first install |
| Laptop | Windows 10/11 or Linux, about 25 GB free, an ethernet port |
| Ethernet cable | For the first install, through Spot's rear port |
| CORE I/O password | User `spot`. Each robot has its own |

Windows already includes the SSH tools the scripts use. If `CHECK_PACKAGE` reports `ssh` missing, enable **OpenSSH Client** under Settings > Apps > Optional features.

## 3. Installation

**Prepare the package** (once per laptop):

1. Extract the zip to a normal folder, for example `C:\Spot\`. Not an online-only OneDrive folder.
2. Run `windows\CHECK_PACKAGE.cmd` (Linux: `bash linux/CHECK_PACKAGE.sh`). It takes a few minutes and must end with `PACKAGE OK`.

If Windows shows "Windows protected your PC", click **More info** then **Run anyway**.

**Install on a robot** (about 45 minutes the first time, mostly waiting):

1. Plug the cable into Spot's **rear** ethernet port. The robot is `10.0.0.3` there, so set the laptop to `10.0.0.10`, mask `255.255.255.0`:
   - Windows: Settings > Network & internet > Ethernet > IP assignment > Edit > Manual, IPv4 on.
   - Linux: `sudo ip addr add 10.0.0.10/24 dev <interface>` (find the interface with `ip link`).

   `ping 10.0.0.3` should answer.
2. Run `windows\INSTALL_ALL.cmd` (Linux: `bash linux/INSTALL_ALL.sh`) and answer:

   | Question | Answer |
   |---|---|
   | How is this computer connected? | `1` (rear port) |
   | Robot name | e.g. `OC-RBT671-07-00` |
   | Site name | e.g. `OC19OFA` |
   | Base folder | Enter |
   | CORE I/O password | hidden, never saved |

3. Wait for `INSTALL_ALL: DONE. The reader is RUNNING.` A record of the install is written to the package folder as `support_<robot>_install_<date>.txt`.
4. Set the laptop back to automatic IP and unplug. The reader now starts with the robot.

If it stops, fix what the message says and run it again. Finished steps are skipped and an interrupted copy resumes.

If the laptop installed another robot before, it asks `Use the saved robot ...?` first. Answer `n` on a different robot.

**Update** with the same `INSTALL_ALL` from a newer package. The cable is not required: answer `2` on the robot's own Wi-Fi (`192.168.80.3`) or `3` on the site network. Only the program is copied, and the previous version is kept for `ROLLBACK`.

**Robots set up earlier through the web portal.** `INSTALL_ALL` stops and says so. Open `https://10.0.0.3:21443`, go to **Extensions**, delete `VLM_Spot_Inspector` and `VLM_Spot_Inspector_BASE`, then run it again. The base is still on the robot, so it only takes a few minutes.

## 4. Checking the results

After the first mission on a robot:

1. Wait about 30 minutes after the mission ends.
2. In Orbit, open two or three gauge inspections from the run. Each should show a reading card and Key Results.
3. Run `SUPPORT` and keep the `support_...txt` file. Its memory section shows whether the robot has enough room.

`STATUS` gives a summary:

```
VLM_Spot_Inspector 1.6.8

Service    RUNNING since 5.1 h, robot login: payload
Robot      192.168.50.3, last answered 0 s ago
Photos     1711 received | 1457 read | 0 waiting | 0 reading now | 188 set aside
To Orbit   1457 stored on the robot for Orbit | 0 waiting | 0 need attention
Model      stopped | installed: 4b, 2b | free memory 2.2 GiB
```

`RESULTS` lists the latest readings, one line per photo:

```
19:07:51  OCPB1A-PI212-1-30RC   READ        INLET PRESSURE 111.2 psi; OUTLET PRESSURE 117.2 psi   (38 s)
18:47:03  OCPB1A-TI118-1-20RA   SKIPPED     No instrument at this inspection (a thermal inspection ...)
18:45:40  OCPB1A-OCR118-1-20RA  NO READING  -   (15 s)
```

`Model stopped` is normal on a shared robot. `set aside` counts photos waiting for free memory; they are retried automatically.

## 5. Commands

Run from the package folder: `windows\<NAME>.cmd`, or `bash linux/<NAME>.sh`. The laptop must be connected to the robot (cable, robot Wi-Fi or site network), except for `CHECK_PACKAGE` and `MAKE_PACKAGE`.

| Command | What it does |
|---|---|
| `INSTALL_ALL` | Install or update everything on one robot |
| `STATUS` | Running or not, photo counts, latest readings, free memory |
| `RESULTS` | Latest readings |
| `LOGS` | Last lines of the service log |
| `SUPPORT` | One text file with check, status, results, logs and memory history |
| `STOP`, `START`, `RESTART` | Turn the reader off (stays off after reboot), on, or restart it |
| `ROLLBACK` | Go back to the previous version (about a minute) |
| `UNINSTALL` | Remove the boot service. Program, results and base stay on the robot |
| `ASSET_TABLE` | Put a different asset table on the robot |
| `SAVE_ROBOT_ACCOUNT` | Only if `STATUS` says `NEEDS A ROBOT LOGIN` |
| `CHECK_PACKAGE` | Check the package on the laptop |
| `MAKE_PACKAGE` | Build the package (section 8) |

`INSTALL_ALL` runs these steps in order; they can also be run one at a time: `CONFIGURE` (connection and login key), `CHECK` (read-only check of the CORE I/O), `INSTALL_BASE` (Docker image and models), `INSTALL` (the reader), `ASSET_TABLE`, `STATUS`.

**What runs on the robot**

| What | Where |
|---|---|
| Reader | `/data/home/spot/gauge-ai/app` (previous version in `.../gauge-ai/previous`) |
| Settings and asset table | `/data/home/spot/gauge-ai/config/` |
| Photos, queue, results, logs | `/data/home/spot/autowalk-ai-data/` |
| Model files | `/data/home/spot/vlm-trial/models/` |
| Service | Docker container `spot-gauge-ai`, restarts with the robot |

## 6. Asset table and Orbit tags

The reader is more accurate when it knows each instrument's type, range and unit. This comes from the asset table, or from tags on the inspection in Orbit. Tags win when both exist.

**Asset table.** `sites/ALL_SITES/assets.csv` covers every site (787 inspections) and is put on every robot by `INSTALL_ALL`. It opens in Excel.

```
asset_id_or_action,instrument,count,low,high,unit,quantities,fields,note
OCPB1A-PI212-2-30RC,dial,2,0,200,psi,,,2 gauges
FB1A-PI243-3A-40RB,dial,1,0,600,kPa,,,0-600 kPa face with an outer psi ring
OCPB1A-OCR241-1-74RA,display,,,,,,Speed:rpm:0:3600|Frequency:Hz:0:60:decimals=1|Current:A:0:400:decimals=1,ABB drive keypad
OCPB1A-TI118-1-20RA,none,,,,,,,
```

| Column | Meaning |
|---|---|
| `asset_id_or_action` | Asset ID or inspection name. A trailing `*` matches every name starting with it; an exact name wins |
| `instrument` | `dial`, `display`, `photohelic`, `rotameter`, `level`, `lamp`, or `none` (not read) |
| `count` | Gauges in one photo |
| `low`, `high` | Full printed scale. A value outside it is never READ |
| `unit` | `psi`, `kPa`, `bar`, `°F`, ... For a gauge with two scales, the one with the bigger numbers |
| `quantities` | Drive keypads: `speed;frequency;current` |
| `fields` | Displays: values to report, `Name:unit:low:high`, separated by `\|` |

To change it, edit the CSV (keep the header), then run `ASSET_TABLE` on one robot or build a new package. `developer/merge_tables.py` merges another site's table and stops on conflicting rows.

**Orbit tags**, one per line on the inspection:

```
type=dial  range=0-200  unit=psi
type=dial  range=0-200  unit=psi  count=2
type=display  field=Dew Point:°C:-110:20
type=none
```

**Photo tips.** The instrument should fill most of the photo. A slightly wider shot is more reliable than a tight zoom that can miss. Avoid glare, and aim at the gauge or screen, not at the label beside it.

## 7. Accuracy and limits

Version 1.6.8 was checked against 614 photos from four robots (OC-RBT671-02-00, -07-00, -13-00, -16-00), 3 to 11 December 2026. Every READ value was compared with the photo.

| Instrument | Result |
|---|---|
| Dial gauges | Close-up and wide photos of the same gauge agree within 1.3 psi on average, 4.5 psi at most (0-200 psi gauges, 45 pairs) |
| Twin-gauge panels | Both gauges read on 34 of 34 photos |
| Drive keypads | 20 of 21 READ values correct (one reads 50.2 A where a blurred photo may show 50.3 A) |
| Thermal and acoustic stops | 248 of 248 skipped |

Steeply tilted gauges can read 2 to 4 psi low because of the viewing angle.

**What it cannot read.** These need a change to the mission or more free memory, not to the reader:

| Case | Fix |
|---|---|
| Tight zoom that misses the gauge | Re-record the step with a little less zoom |
| Photo of a label or warning sign | Re-aim at the gauge or screen |
| Far, blurred or glare-covered screens | Re-record closer or at another angle |
| Flow tubes and level gauges | Need the model (about 4.4 GB free) |

`sites/ALL_SITES/RERECORD_2026-12-05.csv` lists mission steps that need re-recording.

## 8. Building the package (developers only)

Only needed for a new version or a new base. To install robots, use the [prebuilt package](#download-the-package).

The package is this repository plus the base folder `VLM_Spot_Inspector_BASE` (Docker image `inspection-qwen:xavier-r35.4.1-coreio2` and the Qwen3-VL 2B and 4B models, about 10 GB, exported from the OC19 pilot robot on 2 December 2026). The base is inside every FULL zip and on the NUC in `~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE`. Its checksums are pinned in `tools/base_expected.sha256`.

**Windows:**

```
windows\MAKE_PACKAGE.cmd C:\Spot\VLM_Spot_Inspector\VLM_Spot_Inspector_BASE -Zip
```

**Linux:**

```bash
bash linux/MAKE_PACKAGE.sh ~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE --zip
```

Either takes 10 to 30 minutes and needs about 22 GB free. It copies the base in (the source folder is only read), cuts the Docker image into parts under 4 GB, checks every base file, runs `CHECK_PACKAGE`, and writes `VLM_Spot_Inspector_<version>_FULL.zip` next to the repository folder. Distribute it only if it ends with `PACKAGE OK` and `PACKAGE READY`.

Linux opens every base file (each Docker layer and model file). Windows checks every file against the pinned checksums, and also opens them if Python 3 is installed; a base other than the 2 December one needs Python 3.

For a FAT32 USB drive, copy the package folder instead of the zip (FAT32 cannot hold files over 4 GB).

**Repository layout**

| Path | Runs on | Contents |
|---|---|---|
| `app/` | CORE I/O | The reader (Python 3.8, ARM64 libraries bundled in `app/vision_wheels`, `app/sdk_wheels`) |
| `app/service/coreio.sh` | CORE I/O | Start, stop, status, results, logs |
| `tools/` | CORE I/O and laptop | Install helpers, base checksums, `check_base_files.py` |
| `windows/`, `linux/` | Laptop | The commands in section 5 |
| `sites/` | | Asset tables |
| `developer/` | Laptop | `make_release.sh`, `refresh_checksums.py`, `merge_tables.py`, install tests, accuracy scripts |

**Making a new version**

1. Change the code and add a test in `app/tests/`. Run `cd app && python3 -m pytest -q tests` (1.6.8: 675 pass; 5 need the robot's OCR models).
2. Set the version in `VERSION`, `app/VERSION`, `app/mission_inspection/__init__.py`, `app/mission_inspection/hybrid.py`, `app/PILOT_MANIFEST.json` and `app/tests/test_v140.py`.
3. Refresh the reader's checksums, or the install will refuse it: `python3 developer/refresh_checksums.py app <version>`, then `python3 app/VERIFY_PACKAGE.py`. New files in `app/` must first be added to `app/PACKAGE_FILES.json`.
4. Build the package as above, install it on one robot, run a mission and check the Key Results before handing it out.

**Version history**

| Version | Date | Changes |
|---|---|---|
| 1.6.8 | 13 Dec 2026 | Readings taken on a smaller inner scale go to REVIEW; unit corrections in the asset table; starts at 1.95 GB on busy robots; package can be built on Windows |
| 1.6.7 | 13 Dec 2026 | Both gauges found on twin-gauge panels |
| 1.6.6 | 10 Dec 2026 | Thermal and acoustic stops skipped on every robot; nothing sent to Orbit for them |
| 1.6.5 | 10 Dec 2026 | Only PTZ photos read; photos stopped by the memory guard are retried |
| 1.6.4 | 9 Dec 2026 | Drive keypad reader used for VFD and HVAC screens |
| 1.6.3 | 9 Dec 2026 | One asset table for all sites, applied without questions |
| 1.6.2 | 7 Dec 2026 | Drive keypad reader |
| 1.6.1 | 7 Dec 2026 | Previous version always kept for `ROLLBACK` |
| 1.6.0 | 5 Dec 2026 | Everything in one package; SSH install from Windows or Linux |
| 1.5.0 | 29 Nov 2026 | First release as VLM Spot Inspector |

## 9. Troubleshooting

Start with `SUPPORT`. The file it writes has the status, recent readings, the service log and the memory history.

| Symptom | Cause | Resolution |
|---|---|---|
| `cannot reach 10.0.0.3 port 20022` | Cable or laptop address | Use Spot's rear port, set the laptop to `10.0.0.10`, check `ping 10.0.0.3` |
| `did not accept the password for user spot` | Wrong password | Check the password for this robot. Repeated attempts can lock the account for a while |
| `... is not the saved robot ...` | Different robot from last time | Run again and answer `n` to `Use the saved robot` |
| `installed ... as a Spot Extension` | Old web-portal install | Delete the two extensions in the portal (section 3) |
| `... is damaged or incomplete` | Bad copy of the package | Run `CHECK_PACKAGE`, then extract the zip again |
| `PACKAGE OK FOR UPDATES ONLY` | Package without the base | Fine for updates; new robots need the FULL zip |
| No Key Results right after the mission | Robot busy while walking | Wait 30 minutes after the mission ends |
| Still nothing after 30 minutes | Reader not running, or not enough memory | Run `STATUS`; if `RUNNING`, look at the memory section of `SUPPORT` |
| `NEEDS A ROBOT LOGIN` | Robot refused the payload login | Approve the payload in Spot's admin console, or run `SAVE_ROBOT_ACCOUNT`, then `RESTART` |
| NO READING on the same inspection every run | Camera misses the instrument | Re-record the mission step |
| Many REVIEW on one instrument | Range or unit unknown | Add it to the asset table or as Orbit tags |
| A value is clearly wrong | | Send `SUPPORT` and the Orbit export of the run, with the inspection name |
| A new version misbehaves | | Run `ROLLBACK`, then send `SUPPORT` |

## 10. Security and data

The CORE I/O password is typed once per install. It is never saved, never put on a command line and never written to a file, including support files. The first install adds a login key (`spot_gauge_ai_ed25519` in the laptop user's `.ssh` folder) to the robot so later connections need no password. The package folder remembers the last robot's identity (`robot.conf`, `.known_hosts`) and refuses to connect to a different robot without asking.

No network port is opened and no firewall setting is changed. The reader reads photos and writes results through the robot's own data store using the payload's credentials, and sends nothing outside the robot.

Photos and results stay on the robot. Do not commit `robot.conf`, `.known_hosts`, `support_*.txt`, the base folder, or mission exports to this repository; `.gitignore` excludes them.
