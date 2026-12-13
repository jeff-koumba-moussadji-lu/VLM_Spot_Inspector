# VLM_Spot_Inspector V1 (build 1.6.7)

Reads gauges, displays and other instruments in Spot Autowalk inspection photos **on the robot's Core I/O**
(classical computer vision + a local Qwen3-VL model) and stores every value on the same inspection in Orbit:
a reading card and **Key Results**. The robot never stops or waits at an inspection; photos are read in the
background and the results reach Orbit a few minutes later.

## One package: everything is inside

Technicians get **one zip**, `VLM_Spot_Inspector_1.6.7_FULL.zip` (about 10.2 GB). Unzipped, it is one folder,
`VLM_Spot_Inspector`, and nothing else is needed:

| Inside `VLM_Spot_Inspector` | |
|---|---|
| `windows\` and `linux\` | the scripts: double-click the `.cmd` files on Windows, `bash linux/….sh` on Linux |
| `VLM_Spot_Inspector_BASE\` | the Docker image and the four Qwen3-VL model files (10 GB), exported from the OC19 pilot robot |
| `sites\` | the site asset tables, and the inspections to re-record (`sites/ALL_SITES/RERECORD_2026-12-05.csv`) |
| `README.md`, `TEST_BEFORE_HANDOUT.md` | this guide, and the test plan used before the package was handed out |
| `PACKAGE_FILES.sha256`, `tools\`, `app\` | the checksum of every file, the Core I/O tools, the reader itself |

**Before going to a robot:** unzip it on the computer's own disk (Windows: right-click > Extract All, 10 to 20
minutes; not in an "online-only" OneDrive folder), keep the folder name, then run **CHECK_PACKAGE**:

| Windows (`windows` folder) | Linux (from the top folder) |
|---|---|
| double-click `CHECK_PACKAGE.cmd` | `bash linux/CHECK_PACKAGE.sh` |

It checks every file of the package, the 10 GB base against the checksums recorded when it was exported from the
pilot robot, the site tables and this computer's SSH tools (2 to 5 minutes, no robot needed). It ends with
`PACKAGE OK` or with the files to copy again. The zip can be deleted once it says `PACKAGE OK`.

**One folder installs any number of robots**, one after the other. INSTALL_ALL remembers the last robot and asks
`Use the saved robot ...?`: on the next robot answer **n**. Pressed Enter by mistake on another robot? It stops at
once with `... is not the saved robot ...` and changes nothing.

## What you need

* The package, unzipped, with `CHECK_PACKAGE` saying `PACKAGE OK` (about 20 GB free on the computer for the zip and the
  folder).
* The Core I/O password of the user `spot` of **this** robot (each Core I/O has its own). It is never stored.
* The Core I/O registered as a payload in Spot's admin console (normal Core I/O setup), Spot CAM PTZ fitted.
* A computer connected to the robot. For the first install: an **ethernet cable in Spot's rear ethernet port**
  (fastest and most reliable). Later updates also work over the robot's Wi-Fi or the site network.
* **Windows** 10 (1809 or newer) or 11, with the OpenSSH Client (Settings > Apps > Optional features; usually
  already on). Double-click the `.cmd` files in the `windows` folder, or run them in a Command Prompt.
  If Windows shows "Windows protected your PC", choose More info > Run anyway.
* **or Linux** (for example the NUC): run the `.sh` files with `bash` from the top folder.

## Install a robot (technician, on site, about 45 minutes)

**1. Cable.** Plug the computer into **Spot's rear ethernet port**. The robot is `10.0.0.3` there, so the computer needs
an address in `10.0.0.x`:

* **Windows:** Settings > Network & internet > Ethernet > IP assignment > Edit > Manual > IPv4 on:
  IP address `10.0.0.10`, subnet mask `255.255.255.0`, nothing else. (Or, in a Command Prompt run as administrator:
  `netsh interface ip set address name="Ethernet" static 10.0.0.10 255.255.255.0`.)
* **Linux:** `ip link` shows the cable's interface (for example `enp86s0`), then
  `sudo ip addr add 10.0.0.10/24 dev enp86s0` (gone after a reboot).

Check: `ping 10.0.0.3` answers.

**2. Run INSTALL_ALL.**

| Windows (`windows` folder) | Linux (from the top folder) |
|---|---|
| double-click `INSTALL_ALL.cmd` | `bash linux/INSTALL_ALL.sh` |

It asks a few questions, then does everything by itself:

1. **How this computer is connected:** answer **1** (Spot's rear ethernet port). Then a robot name and a site name.
2. **The base folder:** press **Enter**. It is `VLM_Spot_Inspector_BASE` inside this package, found by itself.
   (Only the files the robot does not have are copied; a robot that already has the base gets nothing.)
3. **The Core I/O password** of the user `spot`. Typed once, hidden, never saved. Windows may ask once more at the
   very first connection.

Nothing else is asked. The site's asset table (instrument type, range, unit and the values of each keypad) is the
one named in `sites/DEFAULT`: `ALL_SITES`, one table for every site (OCPB1A, OCBC1, OC33, FB1A, SS6, F28, D1X3A and
the patterns of the test robots' missions), put on every robot without a question; the robot's
previous table is kept as `assets.csv.previous`. To change it later on one robot: `ASSET_TABLE`.

Then it installs a login key, checks the Core I/O, copies what the robot is missing of the base (10 GB: about
6 minutes on the cable), loads the Docker image (about 25 minutes on the Core I/O), installs the program and boot
service, adds the asset table, and waits for STATUS `RUNNING`. It writes a `support_…_install_….txt` record of the
install in the top folder.

**If it stops** (cable pulled, laptop asleep, a message): fix the cause and run INSTALL_ALL again. Everything finished is
skipped, and a file that was being copied **continues where it stopped**. A file that arrives damaged is found,
removed and copied again on the next run.

**3. Afterwards:** set the computer's ethernet back to automatic (Windows: IP assignment > Automatic (DHCP);
Linux: `sudo ip addr del 10.0.0.10/24 dev enp86s0`). Run a short mission from Orbit (see step 7 below).

**A robot that was installed through the CORE I/O web portal** (extensions `VLM_Spot_Inspector` and
`VLM_Spot_Inspector_BASE`): INSTALL_ALL stops at step 2 and says so. Uninstall both extensions first
(`https://10.0.0.3:21443`, robot admin account > Extensions > trash icon), then run INSTALL_ALL again. The program,
settings, results, model files and Docker image stay on the robot, so only a few minutes remain.

## Robots that also run other extensions

Many robots also run other extensions (hazard_detection, network-daq, SensorPointing ...) that must stay on.
The reader shares the Core I/O with them and always gives way:

* CHECK (and INSTALL_ALL step 2) lists them with their memory and CPU use.
* A photo stopped because the Core I/O was busy is read again later, usually after the mission, up to 6 times.
  Its Key Results reach Orbit later instead of never.
* With less than about 4.4 GiB free the model is not used: dials, displays and lamps are read with geometry and OCR.
* Drive keypads (speed rpm, frequency Hz, current A listed in the asset table) are read row by row without the
  model; speed and frequency are READ only when they agree with an AC motor (rpm / Hz), current only on such a
  confirmed screen. Anything not confirmed goes to REVIEW with its value.
  **The asset table matters most on these robots**: it gives the reader each instrument's type, range and unit.
* `SUPPORT` adds a MEMORY section (free memory per hour, other containers, photos not read yet and why).
  Send it after the first missions on such a robot.

## Update a robot later (Wi-Fi is fine)

Run INSTALL_ALL from the new package. For robots that already have the base, the package without the base
(`VLM_Spot_Inspector_<version>_TECHNICIAN.zip`, about 140 MB) is enough: its CHECK_PACKAGE ends with
`PACKAGE OK FOR UPDATES ONLY`. Choose **2** (the robot's Wi-Fi, robot `192.168.80.3`) or
**3** (the robot's IP on the site network), or the cable as before. The base is not copied again; only the program
(about 140 MB) goes over. The version that was running stays on the Core I/O (`ROLLBACK` goes back to it).
Running INSTALL_ALL again with the same version (for example after it stopped) keeps that older version as the
one ROLLBACK goes back to.

New model files later: put them in a new base folder with its `SHA256SUMS`. Only the files the robot does not have
are copied, and a copy that drops on Wi-Fi continues where it stopped instead of starting over.

The base folder may also hold a big file in parts, as copied through a FAT32 USB drive
(`inspection-qwen_xavier-r35.4.1-coreio2.tar.gz.part00`, `.part01`, ...): leave them as they are. They are checked
on the computer, copied, and joined on the Core I/O.

## Install step by step (the same thing, one command at a time)

| Step | Windows (`windows` folder) | Linux (from the top folder) | What it does |
|---|---|---|---|
| 1 | `CONFIGURE.cmd` | `bash linux/CONFIGURE.sh` | Asks how this computer reaches the robot (1 rear ethernet port, 2 robot Wi-Fi, 3 site network, 4 payload network), a robot name and a site name; tests the connection; offers a login key. |
| 2 | `CHECK.cmd` | `bash linux/CHECK.sh` | Lists what is present and missing on the Core I/O. Changes nothing. Ends with `PREFLIGHT: READY` or a list of MISSING items. |
| 3 | `INSTALL_BASE.cmd` | `bash linux/INSTALL_BASE.sh` | Once per robot. Copies the base inside this package, only what the Core I/O is missing (a stopped copy continues when run again), checks it, loads the image, places the model files. Skips if already there. |
| 4 | `INSTALL.cmd` | `bash linux/INSTALL.sh` | Installs (or upgrades) the reader and its boot service. Asks the Core I/O password for `sudo` once. Ends with `INSTALLED`. |
| 5 | `ASSET_TABLE.cmd` | `bash linux/ASSET_TABLE.sh sites/<SITE>/assets.csv` | Optional, raises accuracy: the range, unit and type of each instrument at this site. |
| 6 | `STATUS.cmd` | `bash linux/STATUS.sh` | Must say `RUNNING`. |
| 7 | Run a short mission from Orbit | | After a few minutes each inspection shows a reading card and Key Results under "Gauge AI". |

When step 4 prints `INSTALLED` you can disconnect. The reader starts by itself at every power-up.

**If something stops:** run `SUPPORT.cmd` (or `bash linux/SUPPORT.sh`) and send the `support_….txt` file it
writes in the top folder.

## When INSTALL_ALL stops

| Message | Do |
|---|---|
| `This computer cannot reach 10.0.0.3 port 20022` | Cable in Spot's **rear** port? Computer address set to `10.0.0.10`? `ping 10.0.0.3`. |
| `the Core I/O did not accept the password for user spot` | Check the password for **this** robot's Core I/O. Don't retry many times: the account may lock for a while. |
| `installed ... as a Spot Extension` | Uninstall the two extensions in the portal (see above), run again. |
| `... is not the saved robot ...` | The cable is on another robot than last time: run again and answer **n** to `Use the saved robot`. |
| `copying ... keeps failing` / `stopped answering` | Connection lost. Check the cable or Wi-Fi, run again: the copy continues. |
| `... is damaged or incomplete ... Copy the package again` | A base file on this computer is incomplete. Run CHECK_PACKAGE: it names the files; copy the package again. |
| `/data free: ... (need 25 GB ...)` in the check | The Core I/O is short of space; tell the person in charge of the robot. |
| anything else | Send the `support_…_install_….txt` file from the top folder. |

## Everyday commands (same names, `.cmd` on Windows, `bash linux/….sh` on Linux)

| Command | |
|---|---|
| `STATUS` | Running? Counts, Key Results, latest readings |
| `RESULTS` | Latest readings |
| `LOGS` | Last lines of the service log |
| `STOP` / `START` / `RESTART` | Off (stays off after reboot) / on / restart. Missions and Orbit work the same without the reader. |
| `INSTALL` | Upgrade to the version in this folder. The previous version is kept on the Core I/O. |
| `ROLLBACK` | Go back to the previous version |
| `UNINSTALL` | Remove the boot service. Program, photos and results stay on the Core I/O. |
| `SAVE_ROBOT_ACCOUNT` | Only if STATUS says `NEEDS A ROBOT LOGIN` |
| `SUPPORT` | Writes one text file with check, status, results and logs for support |
| `CHECK_PACKAGE` | Checks this package on this computer (no robot needed): every file, the base, the site tables |

## What STATUS says

| STATUS | Meaning | Do |
|---|---|---|
| `RUNNING since …` | Connected to Spot, waiting for inspection photos | Nothing |
| `WAITING FOR THE ROBOT` | Spot is off or not reachable from the Core I/O | Nothing; it connects by itself |
| `RESTARTING in … s` | A session ended (reboot, network); retrying | Nothing; if it stays, `LOGS` |
| `NEEDS A ROBOT LOGIN` | The robot refused the Core I/O payload credential | Approve the payload in the admin console, or `SAVE_ROBOT_ACCOUNT`, then `RESTART` |
| `STOPPED` | STOP was run, or not installed | `START` or `INSTALL` |

## What goes to Orbit

For every inspection photo, on the same inspection: the reading card (photo with marks, value, unit, status,
time), the result JSON, the reading as metadata, and **Key Results** (heading "Gauge AI"): every value found
(name, number, unit), READ or REVIEW, plus **Reading status: 2 = READ, 1 = REVIEW, 0 = NO READING**.
A stop with no instrument (thermal stop, `type=none`) gets no Key Results.

* READ: two independent pieces of evidence agree.
* REVIEW: a value was found but not confirmed: often right, sometimes wrong.
* NO READING: nothing reliable found (instrument not in the photo, blur …).

For the data team (Seeq): pull `keyResults` per capture from Orbit's API (`GET /api/v0/run_captures`, read-only
token). Suggested: trend all values, alert only on Reading status = 2. Value names stay the same run after run.

## Telling the reader what it looks at (optional)

Strongest first: **Orbit metadata tags on the inspection > asset table > Asset ID > inspection name > photo**.
Without any of it the reader works from the photo alone.

* Orbit tags, one per line: `type=dial|display|photohelic|rotameter|level|lamp|none`, `range=0-200`, `unit=psi`,
  `count=2`, `field=Dew Point:°C:-110:20`. Details: `sites/TAGS.md`.
* Asset table: copy `sites/TEMPLATE/assets.csv` to `sites/<SITE>/assets.csv` and fill it in.
  `sites/ALL_SITES/` is the table of every site and the matching list of Orbit tags. Other tables are merged into it
  with `python3 developer/merge_tables.py` (it stops on any asset listed differently in two tables). A name ending in `*` covers all
  inspections starting with it.
* Camera: aim and zoom the PTZ so the instrument fills most of the photo.

## Making the package (the person preparing the rollout, on the NUC)

New robots do not have the Docker image `inspection-qwen:xavier-r35.4.1-coreio2` or the Qwen3-VL 2B/4B model
files. They come from the OC19 pilot robot: exported on 2 Dec 2026 to the NUC, folder
`~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE` (`image/`, `models/4b/`, `models/2b/`, `SHA256SUMS`,
`BASE_INFO.txt`). The checksums of that export are also in this kit (`tools/base_expected.sha256`), so every copy
can be compared with what came off the robot.

1. Unzip `VLM_Spot_Inspector_<version>_TECHNICIAN.zip` (or GitHub `main` > Code > Download ZIP) on the NUC.
2. In that folder: `bash linux/MAKE_PACKAGE.sh ~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE --zip`
   (10 to 20 minutes, about 20 GB free). It
   * copies the base inside the package (the NUC folder is only read);
   * **opens every base file**: the Docker image layer by layer, each layer against the checksum the image itself
     lists (what `docker load` checks on the robot), and the image id against the one the pilot robot recorded at
     export (`BASE_INFO.txt`); each model file's header and length. A file that was cut, even one whose checksum
     list was made after the cut, is found here. The result goes into `VLM_Spot_Inspector_BASE/BASE_CHECKED.txt`;
   * runs CHECK_PACKAGE;
   * makes **one zip** next to the folder, `VLM_Spot_Inspector_<version>_FULL.zip` (one file of about 10.2 GB; the
     image inside is in parts under 4 GB so every unzip tool takes it). Without `--zip` it leaves the folder only.
3. Test it (`TEST_BEFORE_HANDOUT.md`), then give the zip to the technicians by OneDrive, the network, or USB drives
   formatted **exFAT or NTFS**. A FAT32 drive cannot hold a file over 4 GB: for FAT32, run step 2 with `--usb`
   instead of `--zip` and copy the whole `VLM_Spot_Inspector` folder to the drive.

A new base later (new image or model files): `CONFIGURE` + `EXPORT_BASE` on a robot that has it, then step 2 with
the new folder. CHECK_PACKAGE then says how many files differ from the 2 Dec export (expected for a new base).

Without the base the reader still installs and runs with the classical readers only (needle geometry and OCR);
displays and flow/level instruments then lose the model's help.

## Where things are on the Core I/O

| | |
|---|---|
| Program | `/data/home/spot/gauge-ai/app` (previous version: `/data/home/spot/gauge-ai/previous`) |
| Settings | `/data/home/spot/gauge-ai/config/` |
| Photos, queue, results, logs, asset table | `/data/home/spot/autowalk-ai-data` |
| Model files | `/data/home/spot/vlm-trial/models/{4b,2b}` |
| Boot service | Docker container `spot-gauge-ai` (restart `unless-stopped`); model container `gauge-ai-vlm` only while needed |

## Known limits of V1

* Some instruments are reported as REVIEW: Fisher pressure gauges, ashcroft_dp, king_flow, HygroPro 02/09,
  angled thermometers. Two wrong READs were seen on the pilot: Temp_ashcroft_05 and parker_press_05.
* Flow tubes, levels and lamps are always REVIEW.
* Readings arrive a few minutes after the photo; with the 2B model a display can take 1–2 minutes.
* Details: `developer/RELEASE_NOTES.md`.

## Notes

* The folder keeps the last robot's SSH host key in `.known_hosts`. On another robot, or if a Core I/O is replaced
  or re-imaged, answer **n** to `Use the saved robot` (or run `CONFIGURE` again).
* No port is opened and no firewall is changed. Nothing is installed on this computer.
* `developer/` is for people changing the code (code guide, accuracy bench). Not needed for installing.
