# Autowalk AI sidecar v0.2.0

Start with [START_HERE.md](START_HERE.md). This is a new integration release built from the supplied November 3 handoff. It reuses the installed standalone hybrid reader and Qwen model, with corrections around target selection and reading marks. It is not a newly trained model and does not yet establish the requested accuracy.

## How it fits the existing mission

1. Autowalk navigates, aims the camera, takes its existing inspection image and uploads normally.
2. A separate collector observes saved captures and durably queues originals with their source identity.
3. One Core I/O worker at a time processes the selected instrument using its commissioned profile. The mission never waits for this worker.
4. A separate publisher stores structured metadata and a derived image under the same capture action, referencing the original DataIdentifier. Originals are preserved. Orbit synchronization and display are verified separately.

No mission upload/edit/play, robot command, camera steering, lease, estop, or Boston Dynamics service control is implemented.

## Integration paths

| Path | Source | Where results are stored | Requirement/limit |
|---|---|---|---|
| `daq` (default) | Robot Data Acquisition Store | Local queue plus additive robot-store metadata/image | Included ARM64/Python 3.8 SDK; existing robot credentials; native Orbit late display needs live confirmation |
| `orbit` | Existing Orbit RunCaptures over HTTPS | Local queue and HTTPS results viewer | No SDK installation; Orbit API token and network connectivity; inference starts only after Orbit receives photos |

There is **no invented Orbit capture-upload REST endpoint**. The Orbit path provides an optional embedded WebView. The DAQ publisher records `native_orbit_verified: false`; a storage acknowledgement is intentionally not promoted into a UI-delivery claim.

Original action ID, group, timestamp, channel, image hash, run/capture UUIDs when present, and raw association metadata are retained. Group names are not relabeled as mission UUIDs. New derived channels begin `project-gauge-ai/`; the DAQ collector excludes them from inference to avoid feedback loops.

## Reader changes

- New-view images use the same reference registration and instrument ROI as the classical reader before Qwen sees them.
- Full-frame dial ROIs can be narrowed from the commissioned pivot and scale anchors, retaining padded scale context. No expected reading is used to choose the crop.
- OCR/needle marks are mapped back to the original image coordinates. Conflict and VLM-only readings cannot retain stale classical marks.
- Finite number, configured-unit and physical-scale checks reject invalid outputs without clamping them to plausible values.
- HTTP error bodies, exact local adapter/code/configuration hashes and actual wall times are preserved. Model failures are not converted into successful readings.
- A candidate stays `needs_review` unless the commissioned classical reader's original validation policy accepts it. Reader agreement is not accuracy. No acceptance threshold was lowered to manufacture 85%.

This release handles the existing configured OCR/digital and dial-reader families. Other instrument types require an appropriate profile/reader. It does not automatically commission all instruments, infer scale calibration from the expected answer, or recover information absent from a blurred image.

## Runtime and model

The standard collector, queue, viewer and Orbit client use Python's standard library. The native DAQ path uses the included SDK. Inference imports the existing reader's `.deps`, including OpenCV, RapidOCR, ONNX Runtime, Pillow and NumPy. Qwen GGUF/mmproj files and the existing NVIDIA Docker image are reused on the device; they are not included in the ZIP.

A normal worker deadline is 240 seconds (CLI maximum 270). Two CPU threads, one inference at a time, 2 GiB initial available-memory headroom and a 1.5 GiB running floor are enforced. These controls are not hard GPU partitioning. Client cancellation cannot guarantee that an external server has stopped; timeout/HTTP failures open a persistent worker circuit.

Watch mode continues across missions. Before a request, a temporarily busy/unavailable model or low start headroom pauses work. An unconfigured capture is retained as blocked and does not stop later commissioned instruments. Confirmed results survive subsequent errors. A process interrupted during inference is not automatically retried.

### Optional low-memory Qwen startup

The last recorded handoff state had both model containers stopped. Inspect `CHECK.sh` first. If no model is running, on **Core I/O** in a dedicated terminal:

```bash
cd /data/home/spot/Spot_Autowalk_AI_v0.2.0
bash START_MODEL.sh
```

Keep that terminal open, then use another terminal for `START.sh`. The launcher uses the existing `inspection-vlm` image ID and read-only mounted weights. It refuses to replace a running model or occupy a busy port. It owns a separate labeled container, checks health/idle slots and positive GPU-offload log evidence, and monitors available RAM. Its exact low-memory configuration is recorded locally. It does not download weights or stop robot services.

This uses the previously exercised 2048-context/1024-image-token profile; it does not claim to fix the previous HTTP 500 without a real request. The revised target crops reduce irrelevant input. If loading or a request fails, preserve its log and response for diagnosis. Do not run two Qwen instances.

```bash
bash STOP_MODEL.sh
```

Stops only the matching labeled model created by this release. It does not restart the previous model. Core I/O Docker access may request your existing sudo password; the SDK installation itself needs no sudo.

### Recovery

Read `STATUS.sh`, the named log in `~/autowalk-ai-data/logs`, and `attempts/<job>/<attempt>/failure.json` or `worker_response.json`. After verifying the server has finished and corrected the cause:

```bash
bash CLI.sh recover --ack-server-idle --retry-job JOB_ID_FROM_STATUS
bash START.sh
```

Use the actual ID, not the literal placeholder. Recovery checks `/health` and `/slots`; it does not kill the server or automatically retry other failed captures. If a service is still running with different configuration, use `STOP.sh` before restarting.

DAQ publication receipts are in the queue's `daq_publish:<job-id>` entries. Confirmed artifacts are never submitted again. A timeout after a store RPC is uncertain and requires checking the robot store before any manual resolution. Local publication errors are retained under `publisher_local_error:<job-id>`; repeated calls do not spam writes. There is deliberately no blind “retry all uploads” command.

## Orbit HTTP option

Choose `orbit` during setup, provide the HTTPS origin and API token locally, and optionally your site's CA PEM file. Tokens are saved with mode 0600. TLS checking is always enabled, cross-origin authenticated downloads are rejected, and tokens are not forwarded to the inference child.

The collector saves the instance version, canonical OpenAPI specification and compatibility report in `~/autowalk-ai-data/orbit_preflight/`. Newer Orbit exposes `/api/v0/docs/spec`; for older versions export the JSON linked from your instance's `/api/v0/docs` and add `spec_file` to `config/orbit.json`. Do not use another version's schema as though it described the installed instance.

Capture pagination uses documented timestamp windows, with offset pagination only if the installed contract advertises it. UUID deduplication and repeated bounded scans catch late-visible records. An oversized unsplittable timestamp bucket or exhausted page budget stops visibly instead of silently dropping captures. For long-running installations, constrain `filters`/`channels` and archive completed sessions; a scan limit is an explicit operational limit.

Example optional settings in `config/orbit.json`:

```json
{
  "url": "https://your-orbit-host",
  "token_file": "/absolute/private/path/orbit-token",
  "page_size": 100,
  "max_pages": 1000,
  "channels": [],
  "filters": {}
}
```

An empty channel list collects all JPEG/PNG captures. Use exact inspection camera channels to avoid irrelevant captures. The schema checks fail visibly if your version does not support the required fields.

## Put the results viewer inside Orbit

Boston Dynamics supports HTTPS Custom WebViews. Obtain a site-trusted certificate/key and a DNS name reachable from the operator's browser for the Core I/O viewer. Create a restricted JSON file such as `config/viewer-auth.json` containing a username and a strong password, then `chmod 600` that file. Supply real paths/hostnames in place of these examples:

```bash
bash DASHBOARD.sh --bind 0.0.0.0 \
  --tls-cert /absolute/path/viewer.crt \
  --tls-key /absolute/path/viewer.key \
  --auth-file /absolute/path/viewer-auth.json \
  --public-hostname viewer.example.org \
  --orbit-origin https://orbit.example.org
```

First open `https://viewer.example.org:18783` directly and authenticate. In Orbit Settings → Custom Web Views, add that HTTPS URL. The viewer only permits framing from the specified Orbit origin. Basic-auth credential reuse inside an iframe depends on browser policy; confirm it on the operator tablet/browser. If embedding is blocked, the direct authenticated viewer remains available, and site authentication/proxy configuration needs adjustment.

The loopback gallery plus SSH tunnel remains the default. No unauthenticated HTTP listener is exposed remotely. A WebView does not turn these rows into native Orbit gauge cards or alarms.

## Acceptance: what the five-minute and 85% goals mean

See [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md). Score held-out originals after configuration is frozen, with instrument-specific tolerances and units agreed before evaluation. Report accepted-reading accuracy and provisional-candidate accuracy separately, plus coverage and each instrument family. Missing, blocked, unreadable and failed targets stay in the denominator.

The package measures worker time including per-image setup, VLM request time separately, queue wait, and capture-to-local-result time when clocks are known. DAQ time synchronization normalizes robot timestamps; unsynchronized clocks produce unknown latency. Orbit API timestamps require valid server/client clocks. Native Orbit-visible time is a separate live measurement, not assumed equal to inference time. Queue backlog can exceed five minutes even when each inference is faster.

The initial test should contain one real inspection with a hand-checked reading. Then test a representative moving mission with normal robot services running. The previous 19/36-image development samples are useful regressions, not held-out evidence. Neither past candidate counts nor unit tests establish >85% accuracy.

## Files and validation

- `mission_inspection/`: collectors, durable queue, worker, reader corrections, publisher, viewer and evaluator.
- `sdk_wheels/manifest.json`: pinned offline ARM64 wheels, hashes and Python compatibility metadata. Wheel license files are retained inside the wheels.
- `validation/`: current local test results and explicit untested device checks.
- `docs/SOURCES.md`: official API references and source limitations.

Run `bash TEST.sh` on the device. Local tests include real SDK protobuf construction plus mock transports; no live Spot/Orbit/GPU inference was available during this build. Some execution hosts hide child PIDs in `/proc`; the two detached-process lifecycle tests then skip explicitly and must run on Core I/O.
