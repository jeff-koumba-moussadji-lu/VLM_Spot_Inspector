# Daily use

How to check that VLM Spot Inspector is working, read its status, and update, roll back or remove it.

All commands are in the package folder: double-click the `.cmd` file in `windows\`, or run
`bash linux/<NAME>.sh` from the package folder on Linux. The laptop must be connected to the robot (rear port
cable, the robot's Wi-Fi, or the site network).

## After the first mission on a robot

1. Run a normal mission from Orbit.
2. Wait about 30 minutes after it ends. On robots shared with other extensions, photos are often read once the
   robot is back at rest.
3. In Orbit, open two or three gauge inspections from that run. Each should show a reading card and Key Results,
   including **Reading status**.
4. Run **`SUPPORT`** and send the `support_….txt` file to the person in charge of the rollout. Its memory section
   shows whether this robot has enough room for the reader.

## The commands

| Command | What it does |
|---|---|
| `STATUS` | Is it running? How many photos received and read, the latest readings, free memory. |
| `RESULTS` | The latest readings, one line per photo. |
| `LOGS` | The last lines of the service log. |
| `SUPPORT` | Writes one text file with the check, status, results, logs and memory history, to send to support. |
| `STOP` / `START` / `RESTART` | Turns the reader off (it stays off after a reboot), on, or restarts it. Missions and Orbit work the same without it. |
| `INSTALL` | Updates the reader to the version in this package. The previous version is kept. |
| `ROLLBACK` | Goes back to the previous version (about a minute). |
| `UNINSTALL` | Removes the boot service. Photos and results stay on the robot. |
| `ASSET_TABLE` | Puts a different asset table on this robot. |
| `SAVE_ROBOT_ACCOUNT` | Only if STATUS says `NEEDS A ROBOT LOGIN`. |
| `CHECK_PACKAGE` | Checks the package on the laptop. No robot needed. |

## What STATUS says

```
VLM_Spot_Inspector 1.6.8

Service    RUNNING since 5.1 h, robot login: payload
Robot      192.168.50.3, last answered 0 s ago
Photos     1711 received | 1457 read | 0 waiting | 0 reading now | 188 set aside
To Orbit   1457 stored on the robot for Orbit | 0 waiting | 0 need attention
Model      stopped | installed: 4b, 2b | free memory 2.2 GiB
Key Res.   1325 inspection(s) stored for Orbit Key Results, last 2.5 h ago
```

| Service line | Meaning | Do |
|---|---|---|
| `RUNNING since …` | Connected to Spot and waiting for photos. | Nothing. |
| `WAITING FOR THE ROBOT` | Spot is off or not reachable from the Core I/O. | Nothing. It reconnects by itself. |
| `RESTARTING in … s` | A session ended (reboot, network). It's retrying. | Nothing. If it stays like this, run `LOGS`. |
| `NEEDS A ROBOT LOGIN` | The robot refused the Core I/O's payload login. | Approve the payload in Spot's admin console, or run `SAVE_ROBOT_ACCOUNT`, then `RESTART`. |
| `STOPPED` | STOP was run, or it isn't installed. | `START`, or `INSTALL`. |

**Model `stopped`** is normal on robots shared with other extensions. The reader works without the model; see
[How it works](01_HOW_IT_WORKS.md#sharing-the-robot-with-other-extensions).

**Set aside** counts photos that weren't read yet because the robot was busy. They're tried again automatically
for two days.

## What RESULTS shows

```
  19:07:51  OCPB1A-PI212-1-30RC        READ       INLET PRESSURE 111.2 psi; OUTLET PRESSURE 117.2 psi   (38 s)
  19:06:12  OCPB1A-PI212-1-30RB        READ       Pressure 117.1 psi   (21 s)
  18:47:03  OCPB1A-TI118-1-20RA        SKIPPED    No instrument at this inspection (a thermal inspection …)
  18:45:40  OCPB1A-OCR118-1-20RA       NO READING -   (15 s)
```

Each line: time (UTC), inspection name, result, values, and how long the reading took.

## Updating

Run INSTALL_ALL from the new package. See [Install guide: updating](02_INSTALL.md#updating-a-robot-that-already-has-it).

## Rolling back

If a new version misbehaves on a robot, run **`ROLLBACK`**. It switches back to the version that was running before
the last update, in about a minute. Then run `SUPPORT` and send the file.

## Removing it

`UNINSTALL` removes the boot service: the reader stops and no longer starts with the robot. The program, photos,
results, Docker image and model files stay on the Core I/O, so it can be turned on again with `INSTALL`.
