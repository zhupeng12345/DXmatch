#!/usr/bin/env bash
# M5-4: 一键启动 380 MB 极限轻量化冠军模型 Qwen2.5-0.5B-B03-SFT-v2-Q4_K_M OpenAI 兼容推理服务
# 纯 CPU 零显存，32/32 = 100.0%（含 24 道未见大拓扑留出用例），0 非法修改，~0.9s/call
#
# 用法:
#   bash offline/scripts/serve_sft_0_5b_v2.sh
# 可选环境变量覆盖:
#   MODEL_PATH=/path/to/qwen2.5-0.5b-b03-sft-v2-q4_k_m.gguf
#   LLAMA_SERVER_BIN=/path/to/llama-server
#   HOST=0.0.0.0 PORT=18080 THREADS=8 CTX_SIZE=4096

set -euo pipefail

MODEL_PATH="${MODEL_PATH:-/ExtHDD/Data/Data/models_shared/Qwen2.5-0.5B-B03-SFT-GGUF/qwen2.5-0.5b-b03-sft-v2-q4_k_m.gguf}"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-18080}"
THREADS="${THREADS:-8}"
CTX_SIZE="${CTX_SIZE:-4096}"
MODEL_ALIAS="${MODEL_ALIAS:-qwen2.5-0.5b-b03-sft-v2}"

if [[ -z "${LLAMA_SERVER_BIN:-}" ]]; then
  if command -v llama-server >/dev/null 2>&1; then
    LLAMA_SERVER_BIN="$(command -v llama-server)"
  else
    FALLBACK_BIN="/home/pz/.gemini/antigravity/brain/bd8414fa-a967-4bd2-8a80-ba74e7281e8a/scratch/llama_cpp/llama-b12843/llama-server"
    if [[ -x "${FALLBACK_BIN}" ]]; then
      LLAMA_SERVER_BIN="${FALLBACK_BIN}"
    else
      echo "[ERROR] 未找到 llama-server，请先安装或通过 LLAMA_SERVER_BIN=/path/to/llama-server 指定路径。" >&2
      exit 1
    fi
  fi
fi

if [[ ! -f "${MODEL_PATH}" ]]; then
  echo "[ERROR] 模型权重不存在: ${MODEL_PATH}" >&2
  exit 1
fi

echo "[B03 M5-4] 启动 380 MB 冠军小模型 llama-server OpenAI 兼容服务"
echo "  Binary : ${LLAMA_SERVER_BIN}"
echo "  Model  : ${MODEL_PATH}"
echo "  URL    : http://${HOST}:${PORT}/v1  (model=${MODEL_ALIAS})"
echo "  Config : threads=${THREADS}, ctx=${CTX_SIZE}, jinja=on, pure-CPU 0 VRAM"

exec "${LLAMA_SERVER_BIN}" \
  --model "${MODEL_PATH}" \
  --alias "${MODEL_ALIAS}" \
  --host "${HOST}" \
  --port "${PORT}" \
  --ctx-size "${CTX_SIZE}" \
  --threads "${THREADS}" \
  --jinja \
  --parallel 1 \
  --no-webui
