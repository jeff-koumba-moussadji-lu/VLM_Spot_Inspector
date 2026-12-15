# Build the package

For the person who prepares the package that technicians install. It can be built on **Linux or Windows**; both
give the same package. Technicians don't need this page.

## What goes into the package

| Part | Size | Where it comes from |
|---|---|---|
| **The code** | about 140 MB | This repository (on GitHub: **Code** > **Download ZIP**) |
| **The base**: the Docker image `inspection-qwen:xavier-r35.4.1-coreio2` and the Qwen3-VL 2B and 4B model files | about 10 GB | The folder `VLM_Spot_Inspector_BASE`, exported from the OC19 pilot robot on 2 December 2026. It's inside every FULL zip (on OneDrive), and on the NUC in `~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE`. |

The base is too large for GitHub, so `MAKE_PACKAGE` puts it into the code folder and makes one zip:
`VLM_Spot_Inspector_<version>_FULL.zip`. The checksums of the 2 December base are recorded in
`tools/base_expected.sha256`, so every copy can be compared with what came off the pilot robot.

```mermaid
flowchart LR
    A[Code<br/>GitHub] --> C[MAKE_PACKAGE<br/>Linux or Windows]
    B[Base folder<br/>10 GB] --> C
    C --> D[VLM_Spot_Inspector_x.y.z_FULL.zip]
    D --> E[OneDrive]
    D --> F[USB drive]
    E --> G[Technician laptop:<br/>CHECK_PACKAGE, INSTALL_ALL]
    F --> G
```

## On Windows

1. Download the code (GitHub > **Code** > **Download ZIP**) and extract it, for example to `C:\Build\`.
2. Get the base folder `VLM_Spot_Inspector_BASE` onto the same computer. The easiest source is the last FULL zip
   on OneDrive: extract it and use the `VLM_Spot_Inspector_BASE` folder inside (its image is in parts, which is
   fine). Make sure OneDrive has fully downloaded it (right-click > **Always keep on this device**).
3. Open the `windows` folder and double-click **`MAKE_PACKAGE.cmd`**. Give it the base folder, for example
   `C:\Spot\VLM_Spot_Inspector\VLM_Spot_Inspector_BASE`, then type `-Zip` to also make the zip.

   Or from a Command Prompt:
   ```
   C:\Build\VLM_Spot_Inspector-main\windows\MAKE_PACKAGE.cmd C:\Spot\VLM_Spot_Inspector\VLM_Spot_Inspector_BASE -Zip
   ```

It takes 10 to 30 minutes and needs about 22 GB free. It must end with **`PACKAGE OK`** and **`PACKAGE READY`**.
The zip is written next to the code folder: `C:\Build\VLM_Spot_Inspector_<version>_FULL.zip`.

How Windows checks the base: every file must have exactly the checksum of the 2 December export. If
[Python 3](https://www.python.org/downloads/) is installed, it also opens every file (each layer of the Docker image,
each model file), as Linux does. A base other than the 2 December one can only be packaged with Python 3 installed.

## On Linux (for example the NUC)

```bash
mkdir -p ~/rollout && cd ~/rollout
unzip ~/Downloads/VLM_Spot_Inspector-main.zip && mv VLM_Spot_Inspector-main VLM_Spot_Inspector
cd VLM_Spot_Inspector
bash linux/MAKE_PACKAGE.sh ~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE --zip
```

It needs `python3`, 10 to 20 minutes and about 22 GB free. It must end with **`PACKAGE OK`** and
**`PACKAGE READY`**. The zip is written to `~/rollout/VLM_Spot_Inspector_<version>_FULL.zip`.

## What MAKE_PACKAGE does

1. Copies the base into the code folder. The base folder you give is only read, never changed.
2. Cuts files over 3.9 GB (the Docker image) into parts, so a FAT32 USB drive and every unzip tool can hold them.
   The installer joins them again on the robot.
3. Checks every base file, so a damaged copy is caught here and not on a robot.
4. Runs `CHECK_PACKAGE` on the whole package.
5. With `-Zip` (Windows) or `--zip` (Linux), writes the one zip, without compression (the base is already
   compressed), and reads it back.

If a step fails, it stops with `STOPPED:` and says which file. Nothing half-made is handed out.

## Hand it out

| Route | How |
|---|---|
| **OneDrive** (recommended) | Upload the FULL zip to the shared folder. Technicians download it, extract it and run `CHECK_PACKAGE`. |
| **USB drive, exFAT or NTFS** | Copy the FULL zip. |
| **USB drive, FAT32** | FAT32 can't hold a file over 4 GB. Copy the code **folder** (with the base inside) instead of the zip. |
| **Updates only** | Robots that already have VLM Spot Inspector only need the code: the small TECHNICIAN zip, or the code folder without the base. |

Before handing out a new package widely, follow the [rollout checklist](08_ROLLOUT_CHECKLIST.md) on one robot.

## Changing the code

The steps for a new version (version number, checksums, tests, the TECHNICIAN zip) are in the
[developer guide](../developer/DEVELOPER.md). Then build the package as above.
