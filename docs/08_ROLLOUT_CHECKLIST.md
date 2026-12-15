# Rollout checklist

Use this before handing a new package to everyone. It takes about half a day with one robot.

## 1. The package

- [ ] `MAKE_PACKAGE` ended with `PACKAGE OK` and `PACKAGE READY` ([Build the package](06_BUILD_THE_PACKAGE.md)).
- [ ] On a technician's Windows laptop, the FULL zip extracts and `windows\CHECK_PACKAGE.cmd` ends with `PACKAGE OK`.
- [ ] Optional negative test: rename one model file in `VLM_Spot_Inspector_BASE\models\2b\`, run `CHECK_PACKAGE`:
  it must say `PACKAGE NOT READY` and name the file. Rename it back.

## 2. One robot

- [ ] `INSTALL_ALL` ends with `INSTALL_ALL: DONE. The reader is RUNNING.` ([Install guide](02_INSTALL.md)).
- [ ] Running `INSTALL_ALL` a second time copies nothing and ends with `RUNNING` within a few minutes.
- [ ] One normal mission. About 30 minutes after it ends, gauge inspections in Orbit show a reading card and Key
  Results with Reading status.
- [ ] `STATUS` shows `0 waiting` within about an hour after the mission.
- [ ] `SUPPORT` writes its file, and the file has a `### MEMORY` section.
- [ ] `ROLLBACK` then `STATUS` shows `RUNNING`; `INSTALL` puts the new version back.

## 3. Hand out

- [ ] Upload the **same** FULL zip that passed the checks above to OneDrive. Don't rebuild it after testing.
- [ ] Tell technicians to start with the [Install guide](02_INSTALL.md).
- [ ] Ask each technician to run `SUPPORT` after the robot's first mission and keep the file.
