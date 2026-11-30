# VLM_Spot_Inspector V1 (build 1.5.0)

Reads gauges, displays and other instruments in Spot Autowalk inspection photos **on the robot's Core I/O**
(classical computer vision + a local Qwen3-VL model) and stores every value on the same inspection in Orbit:
a reading card and **Key Results**. The robot never stops or waits at an inspection; photos are read in the
background and the results reach Orbit a few minutes later.

## Get it

On GitHub, branch **`main`**: **Code → Download ZIP**, then unzip. (Or `git clone` the repository.)
Use **one copy of the unzipped folder per robot**: it remembers which robot it talks to.

You also need the **base** folder `VLM_Spot_Inspector_BASE` from OneDrive (Docker image + model files, several GB).
Download it completely (not "online-only") before going to the robot.

## What you need

* The Core I/O password of the user `spot` (from the Core I/O delivery sheet). It is never stored.
* The Core I/O registered as a payload in Spot's admin console (normal Core I/O setup), Spot CAM PTZ fitted.
* A computer connected to the robot: on the robot's Wi-Fi, on the site network the robot is on, or on the
  payload network.
* **Windows** 10 (1809 or newer) or 11, with the OpenSSH Client (Settings > Apps > Optional features; usually
  already on). Double-click the `.cmd` files in the `windows` folder, or run them in a Command Prompt.
  If Windows shows "Windows protected your PC", choose More info > Run anyway.
* **or Linux** (for example the NUC): run the `.sh` files with `bash` from the top folder.

## Install a robot (about 1 hour, mostly copying the base)

| Step | Windows (`windows` folder) | Linux (from the top folder) | What it does |
|---|---|---|---|
| 1 | `CONFIGURE.cmd` | `bash linux/CONFIGURE.sh` | Asks how this computer reaches the robot, a robot name and a site name; tests the connection; offers a login key. |
| 2 | `CHECK.cmd` | `bash linux/CHECK.sh` | Lists what is present and missing on the Core I/O. Changes nothing. Ends with `PREFLIGHT: READY` or a list of MISSING items. |
| 3 | `INSTALL_BASE.cmd` | `bash linux/INSTALL_BASE.sh <base folder>` | Once per robot. Checks the base, copies it to the Core I/O, loads the image, places the model files. Skips if already there. (Windows asks for the base folder.) |
| 4 | `INSTALL.cmd` | `bash linux/INSTALL.sh` | Installs (or upgrades) the reader and its boot service. Asks the Core I/O password for `sudo` once. Ends with `INSTALLED`. |
| 5 | `ASSET_TABLE.cmd` | `bash linux/ASSET_TABLE.sh sites/<SITE>/assets.csv` | Optional, raises accuracy: the range, unit and type of each instrument at this site. |
| 6 | `STATUS.cmd` | `bash linux/STATUS.sh` | Must say `RUNNING`. |
| 7 | Run a short mission from Orbit | | After a few minutes each inspection shows a reading card and Key Results under "Gauge AI". |

When step 4 prints `INSTALLED` you can disconnect. The reader starts by itself at every power-up.

**If something stops:** run `SUPPORT.cmd` (or `bash linux/SUPPORT.sh`) and send the `support_….txt` file it
writes in the top folder.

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
  `sites/EXAMPLE_OC19/` is the OC19 table and the matching list of Orbit tags. A name ending in `*` covers all
  inspections starting with it.
* Camera: aim and zoom the PTZ so the instrument fills most of the photo.

## The base (once, for the person preparing the rollout)

New robots do not have the Docker image `inspection-qwen:xavier-r35.4.1-coreio2` or the Qwen3-VL 2B/4B model
files. They come from a robot that has them (the OC19 pilot robot):

1. On a computer connected to that robot: `CONFIGURE`, then `EXPORT_BASE` with a new local folder. It writes
   `image/`, `models/4b/`, `models/2b/`, `SHA256SUMS`, `BASE_INFO.txt` and checks the download.
2. Upload that whole folder to OneDrive as `VLM_Spot_Inspector_BASE`, keeping the structure.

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

* Each robot folder keeps the robot's SSH host key in `.known_hosts`. If a Core I/O is replaced or re-imaged,
  run `CONFIGURE` again.
* No port is opened and no firewall is changed. Nothing is installed on this computer.
* `developer/` is for people changing the code (code guide, accuracy bench). Not needed for installing.
