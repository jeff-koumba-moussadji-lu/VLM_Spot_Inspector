# Optional language-model assistant

The gauge reader does not need a model. If a local llama.cpp server is already running
(the v0.5.0 model service, or one you start yourself), the gauge worker can consult it
**only** for images it did not accept:

* a measured candidate within 3 % of the scale span of a model candidate, with a
  compatible unit, is confirmed (`ok`);
* a photo with no dial (digital display, counter) gets the model's fields as review
  candidates, exactly as the v0.5.0 general reader produced them;
* an accepted geometry reading is never changed by the model;
* the assistant is skipped when the model is not up and idle or when less than 2.5 GiB
  is available. Its absence never delays a gauge image.

Enable it once: `bash SETUP_GAUGE.sh --username <robot account> --vlm-assist --legacy-root <dir> --replace`
where `<dir>/config/runtime.json` names the local model exactly as in v0.5.0.

## Status: implemented, not measured

The fusion rules are unit-tested with a stand-in model. **No accuracy, latency or
memory figure exists for the assistant**: the model weights could not be downloaded or
run in the build environment, and the handoff contains no completed on-device reading.
Treat every such number as pending a Core I/O measurement.

## Which model

The 8B Q4_K_M profile of v0.5.0 (about 5.0 GB of weights plus a 0.75 GB vision
projector) is what tripped the memory guard while a mission was running. If you want the
assistant, try a smaller official Qwen3-VL GGUF first (2B or 4B, Q4_K_M, with **its own**
mmproj file — a projector from another size does not fit), and measure:

1. free memory during a mission with the model loaded (`free -m`, must stay above 2.5 GiB);
2. seconds per assisted image;
3. agreement with the gauge reader on photos you have checked yourself.

`mission_inspection/model_service.py` still pins the 8B file names; a smaller model is
therefore started by hand for a trial (`llama-server -m ... --mmproj ... --port 8080`
with the v0.5.0 arguments), not by the unattended model service.
