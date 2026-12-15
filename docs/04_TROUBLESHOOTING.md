# Troubleshooting

Start with the message on the screen. Most problems are the connection, the password, or a damaged copy of the
package. If nothing here fits, run **`SUPPORT`** and send the `support_….txt` file.

## During install

| Message | What to do |
|---|---|
| `This computer cannot reach 10.0.0.3 port 20022` | Check that the cable is in Spot's **rear** port and the laptop's address is `10.0.0.10`. `ping 10.0.0.3` must answer. |
| `the Core I/O did not accept the password for user spot` | Check the password for **this** robot. Don't retry many times in a row: the account can lock for a while. |
| `… is not the saved robot …` | The cable is on a different robot than last time. Run again and answer **n** to `Use the saved robot`. A Core I/O that was re-flashed counts as a different robot too. |
| `installed … as a Spot Extension` | Remove the old web-portal extensions first. See [Install guide](02_INSTALL.md#a-robot-that-had-the-old-web-portal-extension). |
| `copying … keeps failing` or `stopped answering` | The connection dropped. Check the cable or Wi-Fi and run again; the copy continues where it stopped. |
| `… is damaged or incomplete … Copy the package again` | A file in the package on the laptop is incomplete. Run `CHECK_PACKAGE`, which names the file, then extract the zip again. |
| `/data free: … (need 25 GB …)` | The Core I/O is short of disk space. Tell the person in charge of the robot. |
| `PACKAGE NOT READY` | Files in the package are missing or damaged. Extract the zip again or get a new copy. |
| `PACKAGE OK FOR UPDATES ONLY` | This is the small package without the base. It can update robots, not install new ones. |

Running INSTALL_ALL again is always safe: finished steps are skipped.

## After install

| What you see | Likely cause | What to do |
|---|---|---|
| No Key Results in Orbit right after the mission | On robots shared with other extensions, photos are read once the robot is at rest. | Wait 30 minutes after the mission ends, then check again. |
| Still no Key Results after 30 minutes | The reader isn't running, or the robot never has enough free memory. | Run `STATUS`. If it says `RUNNING`, run `SUPPORT` and send the file. |
| STATUS says `NEEDS A ROBOT LOGIN` | The robot refused the Core I/O's payload login. | Approve the payload in Spot's admin console, or run `SAVE_ROBOT_ACCOUNT`, then `RESTART`. |
| Many **NO READING** on the same inspection, every run | The camera doesn't frame the instrument (aimed off, too far, glare). | Re-record that mission step with the instrument filling most of the photo. |
| Many **REVIEW** on one instrument | The reader isn't sure of the range, unit or scale. | Add the instrument to the asset table or as Orbit tags. See [Asset table](05_ASSET_TABLE.md). |
| Flow tubes or level gauges always **NO READING** | These need the AI model, which needs about 4.4 GB of free memory. | Expected on robots shared with other extensions. |
| A value is clearly wrong | | Send `SUPPORT` and the Orbit export of that run, naming the inspection. |
| The new version misbehaves | | Run `ROLLBACK`, then send `SUPPORT`. |

## What to send to support

1. The `support_<robot>_<date>.txt` file from `SUPPORT`. It never contains a password.
2. For reading problems, the **Orbit export** of the run (Orbit > the run > Export).
3. One line saying what you expected and what you saw.
