# Accuracy and latency acceptance

The release goal is **more than 85% correct instrument readings**, with each inference **under 300 seconds**. These are test targets. The supplied package and historical results do not establish that either target has been achieved during a moving mission.

## What counts

Score one original image and one commissioned target as an evaluation unit. Match by the original image's SHA-256 and `target_id` (or `element_id`). Freeze the target list before the test. Do not choose the best retry or remove failed captures afterward.

The main accuracy denominator contains **every labelled target**, including unreadable targets, missing outputs, unconfigured targets, errors, and review states. A strict correct reading requires all of these:

- The job completed successfully and the result has `status: "ok"`.
- `value` is a finite number, the unit matches, and the absolute error is within the target's tolerance.
- The source hash and target identifier match the label.

`needs_review` candidates can be numerically correct but are not accepted readings. The evaluator reports their candidate accuracy and coverage separately. Model confidence, OCR/VLM agreement, and completed-job counts are not accuracy measurements.

Unreadable reference images have no numeric ground truth. Correct `unreadable` abstentions are scored separately and **never added to the numeric-reading numerator**. Readable-target accuracy is also reported, but does not replace the all-target denominator. The report flags false accepted readings on unreadable images.

Units are compared exactly after trimming surrounding whitespace. The scorer does not silently convert units or ignore case. Commission conversions before evaluation; for example, `mA` and `MA` are not equivalent. Tolerance is an explicit **absolute error in the label's unit**, selected before evaluation. Digital values normally use zero tolerance when exact digits are required. Analog tolerances should follow the instrument resolution and the use case, not the observed errors.

## Frozen labels, kept outside inference

Keep the ground-truth file on the evaluation workstation. Do not put values in a live binding, runtime prompt, asset profile, calibration reference filename, or inference workspace. A calibration scale is allowed; a current expected measurement is not.

Example `labels.jsonl` (illustrative schema, **not actual benchmark evidence**):

```json
{"source_sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","target_id":"pressure-01","instrument_class":"analog_pressure","readable":true,"value":70.0,"unit":"psi","tolerance":2.0,"split":"held_out","approved":true,"approved_by":"reviewer name"}
{"source_sha256":"fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210","target_id":"display-02","instrument_class":"digital","readable":false,"value":null,"split":"held_out","approved":true,"approved_by":"reviewer name"}
```

Each readable label requires `value`, `unit`, and `tolerance`. Every label requires an explicit `readable` boolean and `split` of `development` or `held_out`. All targets from the same original photograph must remain in the same split. Keep adjacent frames, repeated captures of a fixed scene, and the same asset's near-duplicate views together where practical; a different byte hash alone does not prove independence.

Use historical labelled images for development. Freeze calibration, prompts, model files and the software/configuration hashes before collecting new held-out missions. Cover each commissioned gauge/digital/OCR class, the actual units and scales, glare, viewing-angle changes, unreadable cases, and multiple runs. Resolve disputed labels independently before scoring. The supplied historical 19-image/44-target and 36-image material is development evidence, not new held-out validation.

## Run the evaluator

Export the service results and extract `jobs.json` from the diagnostic ZIP. On any computer with Python 3.8 or newer, from the package directory:

```bash
python3 -m mission_inspection.evaluate \
  --labels /path/to/labels.jsonl \
  --predictions /path/to/jobs.json \
  --output /path/to/new-evaluation.json
```

The evaluator uses only the standard library. It accepts the exported JSON list and normalized JSONL. Existing report files are not overwritten. Missing target IDs from unconfigured/error jobs remain missing target failures; they do not remove labels from the denominator. Duplicate prediction keys are rejected so the operator must select the predetermined attempt rather than the best answer.

Normalized prediction example, useful for other backends:

```json
{"source_sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","target_id":"pressure-01","state":"done","ok":true,"status":"needs_review","value":null,"candidate_value":70.0,"unit":"psi","mode":"live","inference_seconds":83.4,"capture_at":"2026-11-04T17:00:00Z","ready_at":"2026-11-04T17:01:40Z","capture_clock":"local_utc","labels_used":false}
```

`mode` is `live`, `replay`, or `fixture`; do not relabel replay as live. The example's candidate may be correct, but its strict accepted accuracy is zero because the result still needs review.

## Timing and the five-minute goal

The evaluator reports two measurements:

| Measurement | Includes | Excludes |
|---|---|---|
| Inference time | Worker setup and actual per-image reader execution | Upload and queue delay |
| Capture-to-ready | Original capture time through upload, queue wait, and completion | Later Orbit native-display/synchronization delay |

For Store exports, `worker_wall_seconds` is the inference measurement. A valid worker `capture_to_result_seconds` with an identified capture clock is preferred for end-to-end time; otherwise the scorer compares the capture timestamp with persisted job completion. The legacy `processed_at` field is a start timestamp and is deliberately not used as completion.

The capture clock must explicitly be `local_utc` (a robot timestamp converted through Spot time synchronization) or `orbit_api_utc` (the Orbit API capture timestamp). For exported jobs whose provenance is `live_orbit`, the scorer identifies an otherwise unspecified clock as `orbit_api_utc`. A DAQ timestamp marked `robot_unsynchronized`, or a timestamp with an unknown clock, is **not compared to local completion**, even if its text includes `Z`. It stays unknown and fails to demonstrate the latency target. Normalized prediction files must provide `capture_clock` explicitly.

Capture and completion clocks must still be synchronized for reliable end-to-end measurement; that requirement is part of the evaluation declaration. Negative, invalid, or unavailable elapsed times are unknown, not fast results. An invalid explicit duration is not replaced with a more favorable timestamp estimate. The report records the clock and timing basis for every target.

Each deadline is strictly less than 300 seconds; exactly 300 fails. Median/P95/max cover only returned, measured results. Deadline counters use **all labelled targets**, with missing, failed and unknown-time outcomes listed as not demonstrated under the deadline. Report both the percentiles and those counts. Capture-to-ready may exceed five minutes even when model inference meets its target, particularly when images arrive faster than the single worker can process them.

For planning, if images arrive every 30 seconds but average reading time is 90 seconds, backlog grows. Test the real capture cadence over the full mission. Upload delay or an offline Orbit connection can defer the Orbit-source collector until after the mission; no software timer removes that delay.

## Passing evidence

The report includes the observed accuracy and a 95% Wilson interval. A point estimate above 85% is weaker evidence than a lower confidence bound above 85%. Report the number of targets, failures, per-class results, and interval together. A handful of successful examples does not establish general accuracy.

The conservative `passes_measured_accuracy_and_timing_gate` is true only when the held-out set has approved labels, all results are live data, its all-target accepted accuracy and Wilson lower bound both exceed 85%, all inference and capture-to-ready times are under 300 seconds, and the evaluation declaration is complete. The declaration records human assertions; the software cannot independently prove them.

Optional `declaration.json` for that gate:

```json
{
  "held_out_frozen_before_run": true,
  "no_tuning_on_held_out": true,
  "labels_never_used_as_inference_inputs": true,
  "representative_missions": true,
  "same_deployed_configuration": true,
  "capture_clocks_synchronized": true,
  "declared_by": "responsible reviewer"
}
```

Pass it with `--declaration /path/to/declaration.json`. The scorer does not assert native Orbit display or safe robot operation. Verify those separately with the actual installed versions:

1. Run a stationary capture: verify exact original capture/mission association, value, unit, evidence marks, original preservation, and timing.
2. Run the existing mission with the sidecar active: confirm mission execution stays normal and resource pressure does not interrupt either workload.
3. Confirm where the results are visible: companion WebView or supported native attachment. For native DAQ publishing, check that late-added artifacts synchronize and remain associated after Orbit refresh and service restart.
4. Run the frozen held-out mission set and evaluate all targets, including failures. If a target class is weak, improve it on development data and test on a new held-out set.

The unit tests in `tests/test_evaluate.py` use synthetic numeric records to test scoring logic. They are not model accuracy tests.
