# Test before handing the package out (VLM_Spot_Inspector 1.6.7)

For the person preparing the rollout. About one working day with the test robots OC-RBT671-02-00, -07-00, -13-00
and -16-00. Do the parts in order; each step says what you should see. If a step does not show it, stop there, run
`SUPPORT` (if a robot is involved) and send the `support_….txt` file with a photo of the screen.

## A. Make the package (NUC, about 30 minutes)

1. Unzip `VLM_Spot_Inspector_1.6.7_TECHNICIAN.zip` on the NUC, for example into `~/rollout/`
   (gives `~/rollout/VLM_Spot_Inspector`).
2. ```
   cd ~/rollout/VLM_Spot_Inspector
   bash linux/MAKE_PACKAGE.sh ~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE --zip
   ```
   You should see, in this order:
   * five files copied into the package (the image and four model files);
   * `OK  models/...gguf: complete GGUF v3, ... tensors` four times;
   * `OK  image/...: image inspection-qwen:xavier-r35.4.1-coreio2`,
     `OK  ... image id sha256:... is the one the pilot robot had (BASE_INFO.txt)` and
     `OK  ... all N layers complete, each with the checksum the image lists`;
   * `OK  the base is exactly the one exported from the OC19 pilot robot on 2 Dec (5 files)`;
   * `PACKAGE OK`, then `PACKAGE READY: ~/rollout/VLM_Spot_Inspector_1.6.7_FULL.zip` (about 10.2 GB).

   If it says `0 of the 5 files are the ones exported from the OC19 pilot`: that NUC folder is not the 2 Dec export.
   If it says `PROBLEM ... cut or damaged`: that file on the NUC is incomplete. Stop in both cases and tell me.
   (If the NUC only has the USB copy with `.part00`/`.part01`, give that folder: parts are accepted.)

## B. The zip on a technician's Windows laptop (about 45 minutes)

3. Get the FULL zip (10.2 GB) to a Windows laptop: OneDrive; or over the network, from PowerShell on the laptop:
   `scp <nuc user>@<nuc address>:rollout/VLM_Spot_Inspector_1.6.7_FULL.zip C:\Spot\`; or a USB drive formatted
   exFAT or NTFS (a FAT32 drive cannot hold it). Then right-click > **Extract All** to a normal folder such as
   `C:\Spot\` (not inside OneDrive).
   If Extract All refuses the zip, try 7-Zip and tell me which worked.
4. Double-click `windows\CHECK_PACKAGE.cmd`. You should see `all ... kit files complete and unchanged`,
   `the base is exactly the one exported from the OC19 pilot robot on 2 Dec (5 files)`,
   `Docker image and model files opened and found complete when the package was made`, and `PACKAGE OK`.
5. Negative test (2 minutes): rename `VLM_Spot_Inspector_BASE\models\2b\Qwen3VL-2B-Instruct-Q4_K_M.gguf` to
   `x.gguf`, run CHECK_PACKAGE: `MISSING ... is not in the base folder` and `PACKAGE NOT READY`. Rename it back:
   `PACKAGE OK` again.

## C. Linux install on a robot with nothing installed: OC-RBT671-13-00 (about 1.5 hours)

6. Linux laptop (or the NUC) with the unzipped FULL package. Ethernet cable in Spot's **rear** port, then
   `sudo ip addr add 10.0.0.10/24 dev <interface from: ip link>` and `ping 10.0.0.3` answers.
7. `bash linux/INSTALL_ALL.sh`. Answers: `1` (rear port), `OC-RBT671-13-00`, `OC`, **Enter** at the base folder
   (it shows `.../VLM_Spot_Inspector/VLM_Spot_Inspector_BASE`), then the Core I/O password. No table question: it
   shows `Asset table: sites/ALL_SITES/assets.csv (the package's table)`.
   Step 2 lists the other extensions (hazard_detection, network-daq, ...) with their memory: they stay on.
8. **Resume tests**, while step 3 shows the image copying (`image/...tar.gz: copying ... MB`):
   * pull the cable out for 30 seconds, then plug it back. Within about a minute it says
     `the copy stopped; trying again in 5 s`, then `continuing at X of Y MB`, by itself;
   * then press **Ctrl+C** during the copy, and run INSTALL_ALL again (Enter at `Use the saved robot` and at the base
     folder, same table, password). It says `continuing at X of Y MB`: the copy does not start from 0.
9. It ends with STATUS `RUNNING` and writes `support_OC-RBT671-13-00_install_….txt` in the top folder.
10. **Second run:** INSTALL_ALL again with the same answers (Enter at `Use the saved robot` and at the base
    folder). Step 3 says `BASE: OK` and copies nothing; it ends with `RUNNING` within a few minutes.

## D. A mission with Key Results (about 1 hour)

11. From Orbit, run a short mission on OC-RBT671-13-00 that includes dials, displays and an ABB keypad.
    A few minutes after the mission, the inspections show a reading card and Key Results under "Gauge AI".
12. `bash linux/SUPPORT.sh`: the file has a `### MEMORY` section (free memory every minute, the other containers).
13. Expected from the 5 Dec review: dials mostly READ; on drive keypads speed, frequency and current READ when
    they agree with the motor (otherwise REVIEW with the values; far or blurred screens stay REVIEW); the 47 inspections in
    `sites/ALL_SITES/RERECORD_2026-12-05.csv` (camera alignment failed) stay unreadable until they
    are re-recorded. Photos skipped while the Core I/O was busy are read again later: in `STATUS`, the line
    `Photos ... received | ... read | ... waiting` should reach 0 waiting within about an hour after the mission.

## E. Windows install on a robot that had the web-portal install: OC-RBT671-07-00 (about 1.5 hours)

14. First, in the portal (`https://10.0.0.3:21443`, robot admin account > Extensions), delete
    `VLM_Spot_Inspector` and `VLM_Spot_Inspector_BASE` (trash icon). The other extensions stay.
15. Windows laptop from part B: Ethernet set to `10.0.0.10` / `255.255.255.0` (README, step 1), `ping 10.0.0.3`.
16. Double-click `windows\INSTALL_ALL.cmd`. If Windows shows "Windows protected your PC": More info > Run anyway.
    Answers as in step 7 with the name `OC-RBT671-07-00`. Windows may ask the password once more at the first
    connection. The base files the portal install left are kept; only missing ones are copied.
17. It ends with `RUNNING`. `windows\STATUS.cmd` says the same.

## F. Same folder, next robot (about 15 minutes, then the install)

18. Same Windows laptop, move the cable to OC-RBT671-16-00. Run INSTALL_ALL and press **Enter** at
    `Use the saved robot 'OC-RBT671-07-00'`: it must stop at once with `... is not the saved robot ...`.
19. Run it again and answer **n**, then `1`, `OC-RBT671-16-00`, ...: it installs normally.
    (OC-RBT671-02-00 can be done the same way, from Linux or Windows.)

## G. Update over Wi-Fi, and ROLLBACK (about 30 minutes)

20. On OC-RBT671-13-00 (installed in part C), from a laptop on the robot's Wi-Fi (or the site network):
    INSTALL_ALL, answer **n**, then `2` (robot Wi-Fi
    192.168.80.3) or `3` (the robot's site IP). Step 3 says `BASE: OK` (nothing copied), the program (about 140 MB)
    is installed again, it ends with `RUNNING`.
21. `ROLLBACK`, then `STATUS`: `RUNNING` again, on the copy kept from the previous install. `INSTALL` puts the
    current one back.

## Hand-out checklist

- [ ] A: `PACKAGE READY`, with `exactly the one exported from the OC19 pilot robot` and `all N layers complete`
- [ ] B: Windows CHECK_PACKAGE `PACKAGE OK`; the negative test found the renamed file
- [ ] C: Linux install, the copy continued after the cable was pulled, the second run copied nothing
- [ ] D: Key Results in Orbit on the test mission; SUPPORT has the MEMORY section
- [ ] E: Windows install on the robot that had the portal install
- [ ] F: Enter on the wrong robot stopped; `n` installed the next robot
- [ ] G: Wi-Fi update; ROLLBACK and back
- [ ] Send me the `support_….txt` files of the test robots and the Orbit export of the test mission

Hand out the **same FULL zip** that passed part B (do not make it again after testing). Technicians start with
README.md, "One package: everything is inside".
