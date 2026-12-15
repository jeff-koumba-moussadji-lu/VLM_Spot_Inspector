# Install guide

For technicians installing VLM Spot Inspector on a robot. The first install on a robot takes about 45 minutes,
most of it waiting. An update takes about 5 minutes.

## Before you go to the robot

### What you need

- **The package:** `VLM_Spot_Inspector_1.6.8_FULL.zip` (about 10 GB), from OneDrive or from the person preparing
  the rollout. For a robot that already has VLM Spot Inspector, the small `VLM_Spot_Inspector_1.6.8_TECHNICIAN.zip`
  (about 140 MB) is enough.
- **A laptop** with Windows 10 or 11 (or Linux), about 25 GB free, and an ethernet port or adapter.
- **An ethernet cable.**
- **The Core I/O password** for the user `spot` on *this* robot. Each robot has its own. Ask the person in charge
  of the robots.

Windows 10 and 11 already include the SSH tools the scripts use. If `CHECK_PACKAGE` says `ssh` is missing, turn on
**OpenSSH Client** in Settings > Apps > Optional features.

### Unzip and check the package (once per laptop)

1. Right-click the zip > **Extract All**, to a normal folder such as `C:\Spot\`. This takes 10 to 20 minutes.
   Don't extract it into a OneDrive folder set to "online-only".
2. Open the folder `VLM_Spot_Inspector`, then the `windows` folder, and double-click **`CHECK_PACKAGE.cmd`**.
3. Wait 2 to 5 minutes. It must end with **`PACKAGE OK`**.
   - `PACKAGE OK FOR UPDATES ONLY` means you have the small package. It can update robots, not install new ones.
   - `PACKAGE NOT READY` lists the files that are missing or damaged. Extract the zip again, or get a new copy.

If Windows shows "Windows protected your PC" when you double-click a `.cmd` file, click **More info** > **Run
anyway**.

One unzipped folder can install any number of robots, one after the other.

## Install on a robot

### 1. Connect the cable

Plug the cable into **Spot's rear ethernet port**. On that port the robot is always `10.0.0.3`, so the laptop needs
an address next to it:

- **Windows:** Settings > Network & internet > Ethernet > IP assignment > **Edit** > Manual > IPv4 on:
  - IP address `10.0.0.10`
  - Subnet mask `255.255.255.0`
  - leave the rest empty.
- **Linux:** find the cable's interface with `ip link` (for example `enp86s0`), then
  `sudo ip addr add 10.0.0.10/24 dev enp86s0`.

Check the connection: in a Command Prompt or terminal, `ping 10.0.0.3` should get replies.

### 2. Run INSTALL_ALL

- **Windows:** double-click `windows\INSTALL_ALL.cmd`.
- **Linux:** from the `VLM_Spot_Inspector` folder, run `bash linux/INSTALL_ALL.sh`.

It asks a few questions, then does everything by itself:

| Question | Answer |
|---|---|
| How is this computer connected to the robot? | `1` (Spot's rear ethernet port) |
| Robot name | The robot's name, for example `OC-RBT671-07-00` |
| Site name | The site label, for example `OC19OFA` |
| Base folder | Press **Enter**. It finds the base inside the package. |
| Core I/O password | The password for user `spot`. It's hidden as you type and never saved. |

If the laptop installed another robot before, it first asks `Use the saved robot …?`. Answer **n** on a different
robot.

### 3. Wait for RUNNING

INSTALL_ALL works through six steps and shows each one:

1. **Connecting** and installing a login key on the robot.
2. **Checking the Core I/O.** It lists what is there, including other extensions and free memory. It changes
   nothing.
3. **Base.** It copies the Docker image and the AI model files the robot doesn't have yet (about 6 minutes on the
   cable), then loads the image (about 25 minutes). A robot that already has the base skips this.
4. **Program and boot service.** It installs the reader and keeps the previous version for rollback.
5. **Asset table.** It puts the table of all known instruments on the robot.
6. **Status.** It waits until the reader is running.

It ends with:

```
INSTALL_ALL: DONE. The reader is RUNNING.
```

It also writes a record of the install, `support_<robot>_install_<date>.txt`, in the package folder. Keep it.

### 4. Afterwards

1. Set the laptop's ethernet back to automatic (Windows: IP assignment > **Automatic (DHCP)**; Linux:
   `sudo ip addr del 10.0.0.10/24 dev enp86s0`).
2. Unplug the cable. The reader starts by itself every time the robot powers on.
3. Run a normal mission from Orbit, then check the results (see [Daily use](03_DAILY_USE.md)).

## If INSTALL_ALL stops

Fix what the message says and run INSTALL_ALL again. Everything already done is skipped, and a copy that was cut
off continues where it stopped. The common messages are in [Troubleshooting](04_TROUBLESHOOTING.md).

## Updating a robot that already has it

Run INSTALL_ALL from the new package. The cable isn't required for updates:

| Answer | When |
|---|---|
| `1` | Cable in Spot's rear port (robot `10.0.0.3`) |
| `2` | Laptop on the robot's own Wi-Fi (robot `192.168.80.3`) |
| `3` | Robot on the site network (you type its IP address) |

Only the program is copied (about 140 MB). The base stays on the robot. The version that was running is kept, and
`ROLLBACK` goes back to it.

## A robot that had the old web-portal extension

If the robot was set up earlier through the Core I/O web portal, INSTALL_ALL stops and says so. Remove the two old
extensions first:

1. Open `https://10.0.0.3:21443` in a browser and sign in with the robot's admin account.
2. Go to **Extensions** and delete `VLM_Spot_Inspector` and `VLM_Spot_Inspector_BASE` (trash icon).
3. Run INSTALL_ALL again. The model files and Docker image are still on the robot, so it only takes a few minutes.

## Installing step by step

INSTALL_ALL chains the commands below. They can also be run one at a time, for example to check a robot without
changing anything.

| Step | Windows | Linux | What it does |
|---|---|---|---|
| 1 | `CONFIGURE.cmd` | `bash linux/CONFIGURE.sh` | Asks how to reach the robot, tests the connection, installs the login key. |
| 2 | `CHECK.cmd` | `bash linux/CHECK.sh` | Lists what's present and missing on the Core I/O. Changes nothing. |
| 3 | `INSTALL_BASE.cmd` | `bash linux/INSTALL_BASE.sh` | Copies and loads the Docker image and model files (once per robot). |
| 4 | `INSTALL.cmd` | `bash linux/INSTALL.sh` | Installs or updates the reader and its boot service. |
| 5 | `ASSET_TABLE.cmd` | `bash linux/ASSET_TABLE.sh <file>` | Puts an asset table on the robot. |
| 6 | `STATUS.cmd` | `bash linux/STATUS.sh` | Shows whether the reader is running. |
