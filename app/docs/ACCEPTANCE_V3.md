# Live acceptance for the complete Autowalk pipeline

The automated tests exercise data flow with a fixture model and a simulated robot store. They do not measure Qwen accuracy, Core I/O performance, motion-time resource use, Orbit permissions, synchronization, or the native Orbit screen.

## 1. Prove the processing and publication path on retained images

Use the already collected original inspection images first. Keep the original bytes and source DAQ identity. Each result must carry its capture timestamp, robot, action, group, channel and original data ID.

Check a completed result for all of the following.

- Every visible measurement has its own label, candidate value, unit and status. Check titles and setpoints separately from live measurements.
- Unknown physical instrument identity remains unverified. A capture association does not establish a permanent asset identity.
- The annotated image identifies its mark source. Model-localized rectangles require visual review. They are not measured OCR boxes or calibrated needle geometry.
- Worker and model timing are recorded. Accepted readings and review candidates remain distinct.
- Robot publication receipts identify the reading metadata and the derived image. Associated metadata references the full original DAQ `DataIdentifier`.
- The original photo hash is identical before and after processing.
- An immediate repeat does not create another confirmed publication.

A timeout, HTTP error or interrupted inference leaves its image in the queue history and opens the worker circuit. Investigate the retained error and model state before explicitly retrying a particular job. Uncertain robot publication requires reconciliation with the robot store before any resend.

## 2. Verify Orbit on the installed instance

Run the connection check from Core I/O using the actual Orbit HTTPS origin and an API token. Robot authentication and Orbit authentication are separate tests.

Choose the completed run explicitly. Confirm API access to the original images and the exact associated result artifacts. A match based only on action names or the presence of a channel is insufficient where identifiers cannot establish the association.

Open that run in the normal Orbit interface. Inspect the original action and record whether the derived photo and reading metadata appear and remain associated after refresh. Robot storage confirmation is a separate checkpoint from Orbit synchronization and native display. If the installed Orbit interface cannot render these late-added artifacts, record that limitation and use the authenticated results viewer only as a separately verified integration.

Credentials and private keys do not belong in diagnostic exports or chat output. Share the stage, HTTP status and verification result when diagnosing access.

## 3. Verify automatic processing during an ordinary mission

First establish successful processing on a stationary robot. Then use the normal Autowalk mission in a controlled test with its usual operator present. Start the sidecar beforehand and confirm collector, model and worker readiness. The NUC Ethernet tether must be detached before walking.

For each original inspection, retain four timestamps where available.

| Event | Evidence |
|---|---|
| Camera capture | Original DAQ timestamp with verified time synchronization |
| Local queue ingestion | Queue event and source identity |
| Inference completion | Stored result completion timestamp |
| Orbit visibility | API observation or operator evidence for that exact artifact |

Compare these with authoritative mission start and end times. Filesystem modification time alone does not establish when the mission was running. Check the second repeated mission as well as the first so that persistence, cursor reuse, action association and deduplication are exercised.

Monitor Core I/O RAM, CPU, model errors, queue age and normal robot behavior. One inference worker serializes requests. Its RAM guard limits this application and does not certify robot resource isolation. Retained backlog must remain visible when inference pauses.

## 4. Measure the requested targets

Use fresh, human-adjudicated photos spanning the instrument families, lighting, PTZ views and difficult cases expected in deployment. Keep calibration and prompt-development photos out of the held-out set. The three supplied VFD photos are development examples.

Define an expected field for every target before inspecting predictions. Record the intended measurement label, unit, exact text or numeric tolerance, image SHA-256 and instrument/field identity. Reconcile model-generated field IDs explicitly against these expected fields. Never drop a missing field because the model omitted it.

Report accepted correctness and candidate correctness separately. In this release the general reader produces review candidates. A finite candidate, confidence score, completed request or OCR agreement does not establish correctness. Count missing, unreadable, wrong-field, wrong-unit, conflict and failed outputs in the main denominator. Report results by instrument family alongside the overall proportion and a confidence interval.

The user target is strictly greater than 85% correctness and less than 300 seconds per image. Measure inference wall time and capture-to-result time separately. Queue waiting can cause the latter to exceed the target even when every individual inference is fast. Report median, P95, maximum and deadline failures, including missing or unsynchronized timings. Measure Orbit visibility delay separately when upload or synchronization is delayed.

A successful end-to-end demonstration needs evidence for actual inference, preserved originals, associated publications and Orbit display. Accuracy and timing targets need measured results on the held-out set.
