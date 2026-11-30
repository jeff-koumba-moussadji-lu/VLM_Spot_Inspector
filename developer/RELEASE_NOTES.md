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
