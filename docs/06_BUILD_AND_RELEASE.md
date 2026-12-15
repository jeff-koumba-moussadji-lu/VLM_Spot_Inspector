# Build and release

For the person who prepares a new version and hands it out. Technicians don't need this page.

## How a release is put together

A release has two parts:

| Part | Size | Where it comes from |
|---|---|---|
| **The code** (this repository) | about 140 MB | GitHub |
| **The base**: the Docker image `inspection-qwen:xavier-r35.4.1-coreio2` and the Qwen3-VL 2B and 4B model files | about 10 GB | Exported from the OC19 pilot robot on 2 Dec 2026. Kept on the NUC in `~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE`. |

The base is too large for GitHub. It's added on the NUC with `MAKE_PACKAGE`, which produces the one zip that
technicians install from. The base's checksums are pinned in `tools/base_expected.sha256`, so every copy can be
compared with what came off the pilot robot.

```mermaid
flowchart LR
    A[GitHub<br/>code] --> C[NUC<br/>MAKE_PACKAGE]
    B[NUC backup<br/>base 10 GB] --> C
    C --> D[VLM_Spot_Inspector_x.y.z_FULL.zip]
    D --> E[OneDrive]
    D --> F[USB drive]
    E --> G[Technician laptop<br/>CHECK_PACKAGE, INSTALL_ALL]
    F --> G
```

## 1. Get the code onto the NUC

Either download the technician zip (`VLM_Spot_Inspector_<version>_TECHNICIAN.zip`), or on GitHub open the `main`
branch > **Code** > **Download ZIP**. Then:

```bash
mkdir -p ~/rollout_<version> && cd ~/rollout_<version>
unzip ~/Downloads/VLM_Spot_Inspector_<version>_TECHNICIAN.zip
cd VLM_Spot_Inspector
```

## 2. Build the full package

```bash
bash linux/MAKE_PACKAGE.sh ~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE --zip
```

This takes 10 to 20 minutes and needs about 22 GB free (`df -h ~`). It:

1. copies the base into the package (the NUC backup is only read, never changed);
2. opens every base file: each layer of the Docker image, and each model file's header and length, so a file that
   was cut short is found here rather than on a robot;
3. runs `CHECK_PACKAGE` on the result;
4. writes **`~/rollout_<version>/VLM_Spot_Inspector_<version>_FULL.zip`** (about 10.2 GB).

It must end with `PACKAGE OK` and `PACKAGE READY`. Anything else: don't hand the package out.

## 3. Hand it out

| Route | How |
|---|---|
| **OneDrive** (recommended) | Upload `VLM_Spot_Inspector_<version>_FULL.zip` to the shared folder. Technicians download it, extract it, and run `CHECK_PACKAGE`. |
| **USB drive, exFAT or NTFS** | Copy the FULL zip. |
| **USB drive, FAT32** | FAT32 can't hold a file over 4 GB. Copy the **folder** instead: `cp -r ~/rollout_<version>/VLM_Spot_Inspector /media/<user>/<drive>/`, then `sync`, then eject. Inside the folder the image is already split into parts under 4 GB. |
| **Updates only** | Robots that already have the base only need the small `VLM_Spot_Inspector_<version>_TECHNICIAN.zip`. |

Before a wide rollout, install on one robot, run one mission, and check the results (see
[Daily use](03_DAILY_USE.md#after-the-first-mission-on-a-robot)). `TEST_BEFORE_HANDOUT.md` has the full test plan.

## 4. Publish the code on GitHub

The repository is private: `VLM_Spot_Inspector` on GitHub.

| Branch | What's on it |
|---|---|
| `main` | The version technicians use. Only versions that have run on a robot. |
| `dev` | Work in progress. Changes go here first. |

Publishing a new version:

```bash
git checkout dev
# … change, then test: cd app && python3 -m pytest -q tests
git add -A
git commit -m "1.6.9: what changed"
git push origin dev

# after it has run on a robot:
git checkout main
git merge dev
git push origin main
git checkout dev
```

The `.gitignore` keeps out everything that must never be committed: the base, model files, per-robot settings
(`robot.conf`, `.known_hosts`) and support files.

## 5. Making a new version (developers)

1. Change the code on `dev` and add a test in `app/tests/`.
2. Run the tests: `cd app && python3 -m pytest -q tests`.
3. Update the version in `VERSION`, `app/VERSION`, `app/mission_inspection/__init__.py`,
   `app/mission_inspection/hybrid.py` and `app/PILOT_MANIFEST.json`, and add a section at the top of
   `developer/RELEASE_NOTES.md`.
4. Refresh the checksums of the reader's files: `python3 developer/refresh_checksums.py app <version>`, then
   check them with `python3 app/VERIFY_PACKAGE.py`. A new file in `app/` must first be added by hand to
   `app/PACKAGE_FILES.json`.
5. Build the technician zip: `bash developer/make_release.sh <output folder>`.
6. Build the full package on the NUC (step 2 above).

More in the [developer guide](../developer/DEVELOPER.md).

## A new base later

If the Docker image or the model files ever change: on a robot that has the new base, run `CONFIGURE` and
`EXPORT_BASE` to copy it to the NUC, then build with that folder in step 2. `CHECK_PACKAGE` then reports how many
files differ from the 2 Dec export, which is expected for a new base. Update `tools/base_expected.sha256` once the
new base is confirmed.
