# Recover your completed Autowalk mission • v0.2.1

The v0.2.0 collector compared a set with the list returned by `protobuf` when checking the SDK schema. That operation raised a `TypeError` before robot authentication. `CHECK.sh` checked fewer fields, and `START.sh` reported process launch before the connection was established. This recovery fixes both checks. Your original collector log can confirm the failure observed on your device.

The NUC installs the patch in your existing `/data/home/spot/Spot_Autowalk_AI_v0.2.0` directory. Your actual model, settings, instrument registry, captured photos, queue and live cursor are preserved. The patch backs up changed release files and checks their original hashes.

## Test the two connections independently

On Core I/O, start capture from the existing configured directory.

```bash
cd /data/home/spot/Spot_Autowalk_AI_v0.2.0
bash START.sh --capture-only
```

Enter the password for the Spot **robot account** named in the prompt. To use a different robot username for this session, run `bash START.sh --capture-only --robot-user YOUR_ROBOT_USERNAME`. Use the same override on `START.sh` when enabling inference. The configured username is also used by `RECOVER_MISSION.sh`; edit the `username` field of `config/local.json` if it must change persistently. Do not save a password in that file.

`CAPTURE READY` confirms this process authenticated to Spot, reached the Data Acquisition Store and completed a poll. An empty queue is normal until an image is collected or recovered. If login, directory discovery or a DAQ query fails, the command reports the phase, cause and current log. Run `bash STATUS.sh` for details. Wait for a recent successful `last_poll` from the current `service_id`.

Separately test from Core I/O whether your application can read Orbit. This can be run even if robot login failed.

```bash
bash CHECK_ORBIT.sh
```

Enter the real **Orbit HTTPS origin** shown in the operator browser, then an **Orbit API token** at the hidden prompt. An Orbit administrator can issue a token with permission to read runs, events, captures and their images in Orbit Settings → Developer Features → API. An existing private token file can be used with `--token-file /absolute/path/token`. Give the file mode 600. No token is needed to run `bash CHECK_ORBIT.sh --tls-only` for a network and certificate check. If Orbit uses a private CA, add `--ca-file /absolute/path/site-ca.pem` using the CA from your administrator.

The default command lists recent completed mission runs. Match the actual robot, mission name and time. Then **verify photo access** with the chosen run's UUID. The following prompts for that UUID locally.

```bash
read -r -p 'Selected Orbit run UUID: ' run_uuid
bash CHECK_ORBIT.sh --run-uuid "$run_uuid" --report "$HOME/autowalk-ai-data/orbit-proof.json"
```

Look for `token_authenticated: true`, `image_read_verified: true`, and the reported original capture UUIDs, event UUIDs and channels. This check reads real image bytes and records SHA-256 hashes. A successful token check alone is insufficient to establish photo access. HTTP 401 points to the token, 403 to access for the indicated resource, and `tls_verify` to certificate/hostname trust. TCP failure from Core I/O can occur even when Spot itself uploads normally. A successful NUC test establishes only the NUC's network path.

## Use the mission already completed

On Core I/O, use the ordinary robot credential to read retained captures from its Data Acquisition Store. Keep inference and publication stopped while importing. Capture-only can keep running.

```bash
bash RECOVER_MISSION.sh --hours 24
```

Select the DAQ group and timestamped action rows that correspond to the completed mission. Check UTC timestamps and action names. Type `IMPORT` after examining the selection. The command queues every supported original in the selected records, skips derived channels, and deduplicates against existing live jobs. It keeps the live collector's checkpoint intact. A DAQ group can recur across runs; select only rows matching your mission. `--list` previews without downloading. `--since` and `--until` accept ISO timestamps with timezone offsets for precise time windows.

For standard image captures, the live collector watches new IDs as soon as it is ready. Some payloads store photos as JPEG/PNG files in DAQ data channels. Recovering a verified file photo enrolls that exact channel for subsequent missions on the same robot and epoch. New file channels must be identified this way before they can be followed.

If the robot no longer retains the originals, the Orbit proof can still verify its archive. Add `--import-spool "$HOME/autowalk-orbit-replays" --bindings config/bindings.json` to the selected-run Orbit command to save an isolated replay. Unbound original evidence is saved under the printed directory. Reviewed bindings produce replay jobs; use `bash CLI.sh --data "$replay_directory" worker --enable-inference --strategy hybrid --legacy-root /data/home/spot/coreio-standalone-v2 --limit 100` after setting `replay_directory` to that actual directory and starting the model. These jobs carry Orbit UUIDs. The native DAQ publisher operates on live robot identifiers.

## Review the actual instruments, then enable inference

```bash
bash REVIEW_BINDINGS.sh --list
bash REVIEW_BINDINGS.sh
```

Review each original photo and match it to a configured instrument using its element ID, profile, unit and region of interest. The tool reads actual jobs and can work even when `config/bindings.draft.json` has zero rows. Skip an instrument if its identity or calibration is uncertain. Binding a group limits that match to that exact DAQ group. For future runs, attest a globally unique action name only when that name and channel consistently identify the same instrument across monitored missions. Nothing assumes a specific number of OCRs. Digital displays and analog dials use their commissioned readers.

Your log showed a refused connection to the model endpoint. On Core I/O, use a separate terminal for the model, if it still needs starting.

```bash
cd /data/home/spot/Spot_Autowalk_AI_v0.2.0
bash START_MODEL.sh
```

Keep that terminal open after `MODEL READY`. If an existing model serves port 8080, `CHECK.sh` can verify it instead. In the application terminal run:

```bash
bash CHECK.sh
bash START.sh
bash RESULTS.sh
```

After startup, each new saved mission photo automatically enters the queue. Navigation continues while Core I/O reads the instrument. `RESULTS.sh` shows each job's value/unit, review state, worker time, marks status and additive robot-store receipt IDs. For images with measured geometry, open `DASHBOARD.sh` and use the reading marks toggle. A VLM-only value or reader conflict may have no supported marks.

## Verify the Orbit result separately

For the first real reading, check the source image/action identity in the local result, the derived DAQ receipt(s) in `RESULTS.sh`, and then rerun `CHECK_ORBIT.sh --run-uuid "$run_uuid"`. Look for `project-gauge-ai/reading` and any `project-gauge-ai/marked-image` under the expected event. A derived channel found by the API establishes presence under that event. Open the original inspection in Orbit to check the displayed reading, unit and marks. Robot-store acknowledgement, Orbit API visibility and native UI rendering are separate outcomes.

The under-five-minute and above-85% goals still require measured moving-mission inference and a held-out accuracy evaluation. The patch addresses capture, evidence and credential testing. It does not create a new trained model.

For assistance, share the last `CAPTURE READY` or `STOP` line, the Orbit report's `stage` and `http_status` or `image_read_verified`, and the recovery counts. Keep tokens and passwords private.
