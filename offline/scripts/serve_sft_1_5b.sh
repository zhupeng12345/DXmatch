#!/usr/bin/env bash
# M4-1: 一键启动微调后的 Qwen2.5-1.5B-B03-SFT-Q4_K_M (941 MB) OpenAI 兼容推理服务
# 用法:
#   bash offline/scripts/serve_sft_1_5b.sh
# 可选环境变量覆盖:
#   MODEL_PATH=/path/to/qwen2.5-1.5b-b03-sft-q4_k_m.gguf
#   LLAMA_SERVER_BIN=/path/to/llama-server
#   HOST=127.0.0.1 PORT=18080 THREADS=12 CTX_SIZE=4096

set -euo pipefail

MODEL_PATH="${MODEL_PATH:-/ExtHDD/Data/Data/models_shared/Qwen2.5-1.5B-B03-SFT-GGUF/qwen2.5-1.5b-b03-sft-q4_k_m.gguf}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-18080}"
THREADS="${THREADS:-12}"
CTX_SIZE="${CTX_SIZE:-4096}"
MODEL_ALIAS="${MODEL_ALIAS:-qwen2.5-1.5b-b03-sft}"

if [[ -z "${LLAMA_SERVER_BIN:-}" ]]; then
  if command -v llama-server >/dev/null 2>&1; then
    LLAMA_SERVER_BIN="$(command -v llama-server)"
  else
    echo "[ERROR] 未找到 llama-server，请先安装或通过 LLAMA_SERVER_BIN=/path/to/llama-server 指定路径。" >&2
    exit 1
  fi
fi

if [[ ! -f "${MODEL_PATH}" ]]; then
  echo "[ERROR] 模型权重不存在: ${MODEL_PATH}" >&2
  exit 1
fi

echo "[B03 M4-1] 启动 llama-server OpenAI 兼容服务"
echo "  Binary : ${LLAMA_SERVER_BIN}"
echo "  Model  : ${MODEL_PATH}"
echo "  URL    : http://${HOST}:${PORT}/v1  (model=${MODEL_ALIAS})"
echo "  Config : threads=${THREADS}, ctx=${CTX_SIZE}, jinja=on"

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
