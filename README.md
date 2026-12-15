# VLM Spot Inspector

**Automatic instrument readings for Boston Dynamics Spot.** VLM Spot Inspector reads the gauges, drive screens and
other instruments that Spot photographs during its Autowalk missions. It runs on the robot's Core I/O and posts each
reading to the same inspection in Orbit, as **Key Results**, so nobody has to read the photos by hand.

Version **1.6.8** · Runs on Spot with Core I/O and Spot CAM PTZ · Installed and built from Windows or Linux

---

## What it does

1. Spot runs its normal mission and takes its normal PTZ photos. Nothing changes in the mission.
2. VLM Spot Inspector picks up each photo on the Core I/O and works out what it shows: a dial gauge, a drive
   screen, a display, or nothing to read.
3. It reads the value with computer vision (needle geometry, text recognition). When the Core I/O has enough free
   memory, a local AI vision model (Qwen3-VL) helps with the harder instruments.
4. It checks the value against what it knows about the instrument (range, unit, scale) and says how sure it is:
   **READ**, **REVIEW** or **NO READING**.
5. The result goes to Orbit on the same inspection: a reading card, the values, and a Reading status.

Everything stays on the robot: no cloud service, no internet connection, no change to the mission.

## Documentation

| | |
|---|---|
| [How it works](docs/01_HOW_IT_WORKS.md) | What happens to each photo, what the results mean, sharing the robot with other extensions |
| [Install guide](docs/02_INSTALL.md) | Installing and updating a robot, step by step |
| [Daily use](docs/03_DAILY_USE.md) | Checking it works, the commands, rollback |
| [Troubleshooting](docs/04_TROUBLESHOOTING.md) | Messages, fixes, and what to send for help |
| [Asset table and tags](docs/05_ASSET_TABLE.md) | Telling the reader an instrument's type, range and unit |
| [Build the package](docs/06_BUILD_THE_PACKAGE.md) | Making the package technicians install, on Windows or Linux |
| [Accuracy and limits](docs/07_ACCURACY_AND_LIMITS.md) | How accurate it is and what it can't read |
| [Rollout checklist](docs/08_ROLLOUT_CHECKLIST.md) | What to check before handing out a new package |
| [Developer guide](developer/DEVELOPER.md) · [Release notes](developer/RELEASE_NOTES.md) | For changing the code |

## Quick install

You need the package `VLM_Spot_Inspector_1.6.8_FULL.zip` (on OneDrive), a laptop with an ethernet cable, and the
robot's Core I/O password.

1. Extract the package to a normal folder, for example `C:\Spot\`.
2. Run **`windows\CHECK_PACKAGE.cmd`**. It must end with `PACKAGE OK`.
3. Plug the cable into **Spot's rear ethernet port** and give the laptop the address `10.0.0.10`
   (mask `255.255.255.0`).
4. Run **`windows\INSTALL_ALL.cmd`** and answer: `1`, the robot name, the site name, Enter, the password.
5. Wait for **`RUNNING`**. The reader now starts by itself every time the robot powers on.

On Linux, use the same commands from the `linux` folder: `bash linux/CHECK_PACKAGE.sh`, `bash linux/INSTALL_ALL.sh`.
The [install guide](docs/02_INSTALL.md) explains each step.

## What's in this repository

| Folder | Contents |
|---|---|
| `windows/`, `linux/` | The commands: build the package, install, status, results, support, rollback |
| `app/` | The reader itself, which runs on the Core I/O |
| `sites/` | The asset table: the instrument at each inspection, with its range and unit |
| `tools/` | Helpers copied to the Core I/O during install, and the checksums of the base files |
| `docs/` | This documentation |
| `developer/` | Developer guide, release notes, tests and accuracy tools |

The **base** (the Docker image and the AI model files, about 10 GB) isn't in this repository because it's too large
for GitHub. It's inside the FULL zip on OneDrive (folder `VLM_Spot_Inspector_BASE`) and is added when the package
is built ([Build the package](docs/06_BUILD_THE_PACKAGE.md)).

## Getting help

Run **`SUPPORT`** (`windows\SUPPORT.cmd` or `bash linux/SUPPORT.sh`) with the laptop connected to the robot. It
writes one text file, `support_<robot>_<date>.txt`, in the package folder. Send that file with a short description
of what you saw. It never contains a password.
