# Spot Autowalk runtime repair 0.3.4

This package builds a separate candidate model runtime with CUDA Flash Attention enabled, then runs the existing guarded one-image trial. It is intended for the installed v0.3.3 application at `/data/home/spot/Spot_Autowalk_AI_v0.2.0`.

The original uploaded deployment recipe explicitly set `GGML_CUDA_FA=OFF`. Its final Docker stage copied only compiled binaries, which explains why CMakeCache.txt and flags.make were absent. Current startup logs also show Flash Attention unavailable. Upstream source at the pinned revision supports the observed vision head dimension of 72; the original recipe excluded its CUDA implementation.

## Run from the NUC

Download this ZIP into Downloads, then run:

```bash
cd ~/Downloads
unzip -o Spot_Autowalk_Runtime_Fix_v0.3.4.zip
bash Spot_Autowalk_Runtime_Fix_v0.3.4/DEPLOY_FROM_NUC.sh
ssh spot@192.168.50.5
```

At the `spot@core-io` prompt:

```bash
cd /data/home/spot/Spot_Autowalk_Runtime_Fix_v0.3.4
bash BUILD_AND_TRY.sh
```

Keep this terminal open during compilation. This is a one-time native build and may take substantially longer than an image inference. Build progress is displayed. No Core I/O internet downloads or host package installation are used. A build failure stops the sequence before changing the application or runtime selection; preserve its terminal output.

## What happens

1. Verify the package and installed immutable ARM64 base image.
2. Check available memory/disk, model/worker inactivity and required compiler files. Compile the bundled source using the bundled ARM64 CMake with one CPU and bounded memory, without network or GPU access.
3. Create `gauge-autowalk-runtime:0.3.4-fa`, preserving the original image/tag. Record the immutable image ID, source/tool hashes and build metadata.
4. Install the small optional runtime-selection change with a backup. Select the candidate by its immutable image ID in `config/model_runtime.json`.
5. Run the existing startup checks: actual GPU offload, one idle slot, 2048-token context, and vision Flash Attention enabled. The existing memory guard remains active.
6. Only after readiness, process one eligible queued photo using `TRY_ONE_IMAGE.sh`; print results and diagnostics. The older blocked attempt is not retried automatically.

The same Qwen3-VL 8B weights, image limit, inference deadline, Autowalk recording, capture collector and Orbit publishing code remain in use. Existing publisher services may publish a successful result through their normal path. This package does not start a new publisher or operate the robot.

## After the one-image test succeeds

Review the value/unit, marked image and measured inference time. Then start continuous processing:

```bash
cd /data/home/spot/Spot_Autowalk_AI_v0.2.0
bash START_PIPELINE.sh
bash RESULTS.sh
```

Orbit delivery still requires its own confirmation using the existing `CHECK_ORBIT.sh` and `VERIFY_ORBIT.sh` workflow. A local result or robot DAQ receipt alone does not prove Orbit retrieval or native UI visibility.

## Restore the previous runtime selection

Stop the managed pipeline/model before changing selection:

```bash
cd /data/home/spot/Spot_Autowalk_AI_v0.2.0
bash STOP.sh
bash STOP_MODEL.sh
cd /data/home/spot/Spot_Autowalk_Runtime_Fix_v0.3.4
bash ROLLBACK_RUNTIME.sh
```

Rollback restores the selection saved before activation. It does not remove either Docker image or start a model. The original runtime still lacks CUDA Flash Attention and therefore does not satisfy the v0.3.3 readiness check.

## Validation limits

See VALIDATION.json for software checks performed in the development workspace. Native ARM64 compilation, GPU kernels, real mission inference, latency, accuracy and Orbit delivery require the Core I/O run. This package does not establish the targets of under five minutes per image or greater than 85% accuracy.

Source references:

- Pinned runtime: https://github.com/ggml-org/llama.cpp/tree/1f5accb8d0056e6099cd5b772b1cb787dd590a13
- CUDA head-size-72 support: https://github.com/ggml-org/llama.cpp/pull/16962
- Matching historical warning: https://github.com/ggml-org/llama.cpp/issues/16950
- CMake 3.28.3 distribution: https://pypi.org/project/cmake/3.28.3/

The source archive and CMake wheel retain their upstream license files. No model weights are redistributed.
