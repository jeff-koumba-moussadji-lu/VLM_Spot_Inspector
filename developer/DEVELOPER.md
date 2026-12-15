# VLM_Spot_Inspector: developer guide

For people who change the code. Technicians only need the top-level `README.md` and `docs/`.

## Branches

| Branch | What is on it | Rule |
|---|---|---|
| `main` | What technicians download (Code → Download ZIP). | Only versions that ran on a robot. |
| `dev` | Work in progress. | Change here; merge into `main` after a robot run. |

Both branches have the same layout. Publishing a tested `dev` to `main`:

```
git checkout main
git merge dev
git push
git checkout dev
```

## Layout

| Path | |
|---|---|
| `app/` | Everything that runs on the Core I/O (Python 3.8, ARM64). Copied there by `INSTALL`. |
| `app/service/coreio.sh` | Core I/O side of install / start / stop / status / results / logs / uninstall. |
| `tools/coreio_tools.sh` | Core I/O helper for the install scripts: preflight, base install/export, kit unpack, asset table, rollback. |
| `windows/` | `*.cmd` (double-click) → `ps/*.ps1` (PowerShell 5.1+; built-in `ssh`, `scp`, `tar`). `ps/_robot.ps1` is shared. |
| `linux/` | `*.sh`; `_robot.sh` is shared. Same commands as Windows. |
| `sites/` | The asset table of every site (`ALL_SITES/`), the template, `TAGS.md` (Orbit metadata tags). |
| `docs/` | The user documentation: how it works, install, daily use, troubleshooting, asset table, build and release, accuracy. |
| `developer/` | This guide, release notes, `refresh_checksums.py`, `make_release.sh`, install tests, the offline bench, older reference docs. |
| `app/gauge_reader/keypad.py` | Drive keypad screens (1.6.2): rows read one by one, speed and frequency checked against motor physics. |
| `tools/base_expected.sha256` | Checksums of the base exported from the OC19 pilot robot on 2 Dec 2026 (pinned). |
| `tools/check_base_files.py` | Opens the base files: Docker image layer by layer (as `docker load`), GGUF headers and lengths. |
| `PACKAGE_FILES.sha256` | Written by `developer/make_release.sh`: every file of the package with its checksum (not in git). |

`INSTALL_ALL` (Windows/Linux) chains CONFIGURE → login key → CHECK → INSTALL_BASE → INSTALL → ASSET_TABLE → STATUS
with the Core I/O password typed once. The password goes to the Core I/O on the SSH input only, never on a
command line; `tools/with_password.sh` makes every `sudo` of that one run answer from it, and no file holds it.
The base copy (`send_base` in `linux/_robot.sh`, `Send-Base` in `windows/ps/_robot.ps1`) uploads `SHA256SUMS` to
`gauge-ai/base_upload`, asks `coreio_tools.sh base-needs` which files the robot still lacks (models by checksum, the
image from the state `verify-base` wrote to `gauge-ai/base_status.txt`), checks each needed file on the computer, and
sends it with `sftp put`, or `reput` when a shorter copy is already there, so a dropped link resumes. A file split as
`<file>.part00, .part01 ...` is sent in parts and joined by `install-base`. `install-base` checks every uploaded file,
deletes a damaged one (the next run copies it again), accepts files the robot already has, loads the image, places the
models. Without sftp on the Core I/O the copy falls back to scp (no resume).
`coreio_tools.sh check-extension` (and `unpack-kit`) refuses a robot where the web-portal Spot Extension of this
reader is installed, since both would run a container named `spot-gauge-ai`.

**Packages.** `bash developer/make_release.sh <out>` builds `VLM_Spot_Inspector_<version>_TECHNICIAN.zip` from the
files in git and writes `PACKAGE_FILES.sha256` into it (Windows has no Python, so CHECK_PACKAGE compares
checksums from that list). On the NUC, `linux/MAKE_PACKAGE.sh <base> --zip` puts the base inside, opens it
(`tools/check_base_files.py`), writes `BASE_CHECKED.txt`, runs CHECK_PACKAGE and writes the FULL zip (stored, image in
parts under 4 GB). Package tests: `developer/install_tests/` (test H: base inside the package).

The scripts in `windows/` and `linux/` run on the technician's computer. They never run the reader. They
reach the Core I/O over SSH (port 22 on the payload network, 20022 through the robot), upload
`tools/coreio_tools.sh` and run it, and call `app/service/coreio.sh`. Per-robot settings are in `robot.conf`
in the top folder (no password). The SSH host key is in `.known_hosts`, and the optional login key in
`~/.ssh/spot_gauge_ai_ed25519`.

## How a photo is read (on the Core I/O)

```
Docker container spot-gauge-ai (restart unless-stopped)
└─ mission_inspection/service.py  boot: model broker + one "session" as user spot, restarted when it ends
   └─ session: collector, worker, publisher (mission_inspection/cli.py, services.py)
      collector.py   polls Spot's Data Acquisition store every 5 s; each new PTZ inspection photo → queue
      store.py       SQLite queue + original photos under /data/home/spot/autowalk-ai-data
      worker.py      one photo at a time, in a child process (legacy_bridge.py) with a deadline and memory guard
        └─ hybrid.py   Hybrid.inspect():
             hint            Orbit metadata tags > asset_table.py > Asset ID / inspection name (gauge_reader/hints.py)
             classical       gauge_reader/router.py → dial.py, ticks.py, scale.py, needle.py (dials) / display.py + ocr.py (screens)
             local model     vlm.py: llama.cpp container gauge-ai-vlm, Qwen3-VL 2B or 4B chosen by free memory,
                             started only when a photo needs it (screens, model-only instruments, dial cross-check)
             fusion          fuse_display / fuse_dial / fuse_model_only: a value is READ (ok) only when
                             independent evidence agrees; otherwise REVIEW (needs_review)
             checks          check_display_fields → drop_stray_numbers → check_expected (range, unit, below=,
                             decimals=, other=) → family_mismatch/withhold → demote rules → rounding
             card            gauge_reader/card.py + annotate.py: the image shown in Orbit
      publisher      daq_publish.py: stores the card, result JSON, reading metadata and key_results.py's Key Results
                     on the original inspection in the robot's DAQ store; Orbit syncs them like any capture
service_report.py    what STATUS / RESULTS print
```

A reader error or a missing model never loses a photo: it is still published with a plain reason.
Some modules from earlier versions (pilot*, model_service, unattended, orbit_*, live_service …) are still in
`app/`. Check the imports before removing anything. `live_service.py` (the Network Compute Bridge reader) is
off unless `"live_service": true`, because Spot waits at inspections that call it.

## What must never change (Orbit, Seeq and upgrades depend on it)

* Key Results: heading/roi `Gauge AI`, the `Reading status` name (2 READ / 1 REVIEW / 0 NO READING), value
  names stable from run to run (`key_results.py`).
* DAQ channels `project-gauge-ai/marked-image`, `…/result-json`, `…/reading`, `…/key-results`; the Key Results
  record is `AssociatedMetadata` with reference_id = the inspection's PTZ image DataIdentifier.
* On the Core I/O: container `spot-gauge-ai`, folders `/data/home/spot/gauge-ai` and
  `/data/home/spot/autowalk-ai-data`, model folder `/data/home/spot/vlm-trial/models/{4b,2b}`, image
  `inspection-qwen:xavier-r35.4.1-coreio2`.
* `app/tests/test_product_name.py` checks several of these.

## Tests

```
cd app
python -m pytest -q tests        # 753 on main (1.5.0), 755 on dev (1.5.1)
```

Python 3.8+ with numpy, opencv and onnxruntime for the reader tests. The robot itself needs nothing installed:
the ARM64 wheels are in `app/vision_wheels` and `app/sdk_wheels`.

Offline accuracy: `developer/bench/` (x86 + GPU; see its RUN_BENCH.md). The offline replay does not reproduce
the robot's pointer search exactly (Temp_ashcroft_08: robot 75.1, replay 352). **Check every accuracy change on
a robot before merging into `main`.**

## Changing the version

The version is in `VERSION`, `app/VERSION`, `app/mission_inspection/__init__.py` (`__version__`),
`app/mission_inspection/hybrid.py` (`VERSION`) and the version test in `app/tests/test_v140.py`. After changing
**any** file in `app/`, refresh the checksums, or the install on the robot stops:

```
python3 developer/refresh_checksums.py app 1.5.1
python3 app/VERIFY_PACKAGE.py
```

## Rules the project keeps

* The robot never waits at an inspection; all reading happens after the photo, in the background.
* No new ports, no firewall changes.
* Never store a password or token in a file, an argument or the environment; ask for it hidden.
* Never commit `robot.conf`, `.known_hosts`, `support_*.txt`, the base folder or model/image files
  (`.gitignore` covers these).
* `.gitattributes` turns off line-ending conversion: the `.sh`/`.py` files must stay LF for the Core I/O, the
  `.cmd`/`.ps1` files stay CRLF, and the checksums cover the exact bytes.
