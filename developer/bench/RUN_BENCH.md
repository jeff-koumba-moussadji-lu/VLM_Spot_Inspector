# Measure the hybrid reader on the reviewed photos (RTX 5090 box)

This runs the same reader code as the robot on your 1,636 reviewed photos, with the same Qwen3-VL
files the robot uses, and prints accuracy per instrument type. It is the baseline we do not have
yet: on my machine I can only measure the classical half.

Nothing here touches the robot.

## 1. Once

```
# the two model folders from the robot (run on the NUC, then copy the folder to the 5090 box)
scp -r spot@192.168.50.5:/data/home/spot/vlm-trial/models ./models

# on the 5090 box, in this folder (Python 3.10, 3.11 or 3.12)
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

## 2. Start the model server (one terminal)

Use your llama.cpp build with CUDA. These options match the robot (`app/mission_inspection/vlm.py`):

```
llama-server --model models/2b/Qwen3VL-2B-Instruct-Q4_K_M.gguf \
             --mmproj models/2b/mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf \
             --host 127.0.0.1 --port 8080 --parallel 1 --ctx-size 2048 \
             --n-gpu-layers 99 --image-max-tokens 1024 --jinja
```

## 3. Run (second terminal, venv active)

`--images` is the folder that holds your reviewed photos. Any layout works; photos are matched by content.

```
python hybrid_bench.py --images /path/to/reviewed/photos --split dev  --out runs/dev_2b.jsonl  --model-name "Qwen3-VL 2B"
python hybrid_bench.py --images /path/to/reviewed/photos --split test --out runs/test_2b.jsonl --model-name "Qwen3-VL 2B"
```

A run can be stopped and started again; it continues where it stopped. Then stop the server, start it
with the `4b` files, and repeat with `--out runs/dev_4b.jsonl --model-name "Qwen3-VL 4B"` (and `test_4b`).

Quick check that everything is wired before a long run: add `--limit 20`.

## 4. Send back

The whole `runs/` folder. It holds, per run: the per-photo results, every model answer
(`*.model_answers.jsonl`), and the summary table (`*.summary.json`).

With the recorded answers I can replay the fusion logic here without a GPU (`--replay`), so changes
to the reader can be scored against what the real model said.

## What the table means

- `value_right`: every reference value of the photo matched, within the tolerance you set when labelling.
- `value_and_unit_right`: the same, with the unit.
- `marked_READ` / `READ_and_right`: how many photos the reader accepted, and how many of those were right.
- `--hints none` runs without the instrument code, as for an inspection with no Asset ID in Orbit.

`dev` is for tuning; `test` is the held-out half and is only for reporting.

## On Windows without admin rights (1.3.0)

`SETUP_BENCH.cmd` (uses `bench\wheels` when present, for PCs without internet), `START_MODEL_SERVER.cmd 2b|4b`,
`RUN.cmd ...` (same options as hybrid_bench.py), `OVERNIGHT.cmd` (all four runs, switches models by itself).
`win_bench.py` fills the three things Windows lacks (file locks, folder flush, UTF-8) without changing the reader.
