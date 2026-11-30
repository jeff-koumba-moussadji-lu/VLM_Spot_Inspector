#!/bin/sh
set -eu
umask 077
for tool in /usr/bin/gcc-9 /usr/bin/g++-9 /usr/bin/make /usr/local/cuda/bin/nvcc /usr/bin/python3 /work/cmake/cmake/data/bin/cmake; do
    if [ ! -x "$tool" ]; then
        echo "BUILD STOP: required tool missing: $tool" >&2
        exit 30
    fi
done
test "$(uname -m)" = aarch64 || { echo 'BUILD STOP: native ARM64 required' >&2; exit 31; }
/work/cmake/cmake/data/bin/cmake --version
/usr/local/cuda/bin/nvcc --version
/usr/bin/g++-9 --version
mkdir -p /work/tmp
/work/cmake/cmake/data/bin/cmake -S /work/source -B /work/build \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_C_COMPILER=/usr/bin/gcc-9 \
  -DCMAKE_CXX_COMPILER=/usr/bin/g++-9 \
  -DCMAKE_CUDA_HOST_COMPILER=/usr/bin/g++-9 \
  -DCMAKE_CUDA_COMPILER=/usr/local/cuda/bin/nvcc \
  -DCMAKE_CUDA_ARCHITECTURES:STRING=72 \
  -DGGML_CUDA=ON -DGGML_CUDA_FA=ON -DGGML_CUDA_FA_ALL_QUANTS=OFF \
  -DGGML_CUDA_GRAPHS=OFF -DGGML_CUDA_NO_VMM=ON \
  -DGGML_NATIVE=OFF -DGGML_CPU_ALL_VARIANTS=OFF \
  -DGGML_CPU_ARM_ARCH=armv8.2-a+fp16 \
  -DLLAMA_CURL=OFF -DLLAMA_OPENSSL=OFF -DLLAMA_LLGUIDANCE=OFF \
  -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
  -DLLAMA_BUILD_TOOLS=ON -DLLAMA_BUILD_SERVER=ON \
  -DLLAMA_BUILD_NUMBER=6942 \
  -DLLAMA_BUILD_COMMIT=1f5accb8d0056e6099cd5b772b1cb787dd590a13
/work/cmake/cmake/data/bin/cmake --build /work/build --target llama-server --parallel 1
test -x /work/build/bin/llama-server
