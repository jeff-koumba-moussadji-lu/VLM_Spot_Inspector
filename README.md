# VLM Spot Inspector

**Automatic instrument readings for Boston Dynamics Spot.** VLM Spot Inspector reads the gauges, drive screens and
other instruments that Spot photographs during its Autowalk missions. It runs on the robot's Core I/O and posts
every reading to the same inspection in Orbit, as **Key Results**, so nobody has to read the photos by hand.

Version **1.6.8** · Runs on: Spot with Core I/O and Spot CAM PTZ · Installed from: Windows 10/11 or Linux

---

## What it does

1. Spot runs its normal mission and takes its normal PTZ photos. Nothing changes in the mission.
2. VLM Spot Inspector picks up each photo on the Core I/O and works out what it shows: a dial gauge, a drive screen,
   a display, or nothing to read.
3. It reads the value with computer vision (needle geometry, text recognition). When the Core I/O has enough free
   memory, a local AI vision model (Qwen3-VL) helps with the harder instruments.
4. It checks the reading against what it knows about the instrument (range, unit, expected values) and decides how
   sure it is: **READ**, **REVIEW** or **NO READING**.
5. The result goes to Orbit on the same inspection: a reading card, the values, and a "Reading status".

Everything stays on the robot. No cloud service, no internet connection, no change to the mission.

## Start here

| I want to… | Read |
|---|---|
| Understand what this is and what the results mean | [How it works](docs/01_HOW_IT_WORKS.md) |
| Install it on a robot | [Install guide](docs/02_INSTALL.md) |
| Check that it's working, update it, roll it back | [Daily use](docs/03_DAILY_USE.md) |
| Fix a problem | [Troubleshooting](docs/04_TROUBLESHOOTING.md) |
| Tell the reader about an instrument (range, unit, type) | [Asset table and tags](docs/05_ASSET_TABLE.md) |
| Build the package that technicians install | [Build and release](docs/06_BUILD_AND_RELEASE.md) |
| Know how accurate it is and what it can't read | [Accuracy and limits](docs/07_ACCURACY_AND_LIMITS.md) |
| Change the code | [Developer guide](developer/DEVELOPER.md) · [Release notes](developer/RELEASE_NOTES.md) |

## Quick install (for technicians)

You need the package `VLM_Spot_Inspector_1.6.8_FULL.zip`, a laptop with an ethernet cable, and the Core I/O
password of the robot.

1. Unzip the package to a normal folder, for example `C:\Spot\` (not an online-only OneDrive folder).
2. Run **`windows\CHECK_PACKAGE.cmd`**. It must end with `PACKAGE OK`.
3. Plug the cable into **Spot's rear ethernet port** and give the laptop the address `10.0.0.10`
   (mask `255.255.255.0`).
4. Run **`windows\INSTALL_ALL.cmd`** and answer the questions: `1`, the robot name, the site name, Enter, the
   password.
5. Wait for **`RUNNING`**. That's it: the reader starts by itself every time the robot powers on.

The [install guide](docs/02_INSTALL.md) explains each step, with Linux commands and what to do if it stops.

## What's in this repository

| Folder | What it is |
|---|---|
| `windows/`, `linux/` | The commands technicians run: install, status, results, support, rollback. |
| `app/` | The reader itself. It runs on the Core I/O. |
| `sites/` | The asset table: what instrument is at each inspection, with its range and unit. |
| `tools/` | Helpers the install scripts copy to the Core I/O, and the checksums of the base files. |
| `docs/` | This documentation. |
| `developer/` | Code guide, release notes, test scripts, accuracy tools. |

The **base** (the Docker image and the AI model files, about 10 GB) is not in this repository: it's too large for
GitHub. It's added to the package on the NUC when a release is built (see
[Build and release](docs/06_BUILD_AND_RELEASE.md)).

## Support

When something doesn't look right, run **`SUPPORT`** (`windows\SUPPORT.cmd` or `bash linux/SUPPORT.sh`) with the
laptop connected to the robot. It writes one text file, `support_<robot>_<date>.txt`, in the package folder. Send
that file with a short description of what you saw. It never contains a password.
