#!/usr/bin/env bash
set -euo pipefail

case "${STEELBLOOM_ENGINE:-seppia}" in
  seppia)
    export LD_LIBRARY_PATH="$STEELBLOOM_ENGINE_HOME/lib"
    root="$HOME/llm-eval/qwen4/ista"
    exec "$STEELBLOOM_ENGINE_HOME/bin/seppia" serve "$STEELBLOOM_WEIGHTS" \
      --model-id "$STEELBLOOM_MODEL_ID" --host 127.0.0.1 --port 18098 \
      --ctx "${STEELBLOOM_CHAT_MAX_CONTEXT:-1048576}" --quant kv=seal2,vision=int8 --vision dynamic \
      --vision-path "$root/models/mmproj-BF16.gguf" --kv-grow on --kv-host-budget 6gb \
      --kv-disk "$STEELBLOOM_KV_DISK" --kv-disk-budget 24gb \
      --admin-host 127.0.0.1 --admin-port 18099 \
      --admin-api-key-file "$HOME/.local/state/steelbloom/gpu/seppia-admin.key" \
      --vram-budget "$STEELBLOOM_VRAM_BUDGET" --max-batch 1 --embed-host on \
      --drafter dflash2 --drafter-path "$root/dflash2" --default-effort off
    ;;
  llamacpp)
    export LD_LIBRARY_PATH="$STEELBLOOM_ENGINE_HOME:$STEELBLOOM_LLAMA_CUDA_LIB"
    exec "$STEELBLOOM_ENGINE_HOME/llama-server" --model "$STEELBLOOM_WEIGHTS" \
      --alias "$STEELBLOOM_MODEL_ID" --host 127.0.0.1 --port 18098 \
      --mmproj "$STEELBLOOM_LLAMA_PROJECTOR" --device CUDA0 --n-gpu-layers all --fit off \
      --ctx-size "$STEELBLOOM_CHAT_MAX_CONTEXT" --parallel 1 --jinja --slots
    ;;
  ninfer)
    args=(--model-id "$STEELBLOOM_MODEL_ID" --host 127.0.0.1 --port 18098
          --max-context "$STEELBLOOM_NINFER_MAX_CONTEXT" --max-concurrency 1)
    if [[ -n ${STEELBLOOM_NINFER_EXPERT_RESIDENCY:-} ]]; then
      args+=(--expert-residency "$STEELBLOOM_NINFER_EXPERT_RESIDENCY")
    fi
    if [[ -n ${STEELBLOOM_NINFER_ENGRAM:-} ]]; then
      args+=(--ngram-table "$STEELBLOOM_NINFER_ENGRAM")
    fi
    if [[ -n ${STEELBLOOM_NINFER_ADAPTER:-} ]]; then
      args+=(--lora "$STEELBLOOM_NINFER_ADAPTER")
    fi
    if [[ ${STEELBLOOM_NINFER_VISION:-0} == 1 ]]; then
      args+=(--vision)
    fi
    if [[ -n ${STEELBLOOM_NINFER_DISK_KV_GIB:-} ]]; then
      args+=(--disk-kv-path "$CACHE_DIRECTORY" --disk-kv-gib "$STEELBLOOM_NINFER_DISK_KV_GIB"
             --disk-kv-restore)
    fi
    exec "$STEELBLOOM_ENGINE_HOME/ninfer-serve" "$STEELBLOOM_WEIGHTS" "${args[@]}"
    ;;
  basalt)
    export LD_LIBRARY_PATH="$STEELBLOOM_BASALT_CUDA_LIB"
    args=(--max-context "$STEELBLOOM_CHAT_MAX_CONTEXT" --kv "${STEELBLOOM_BASALT_KV:-int8}" --max-running 1 --no-ui)
    if [[ $STEELBLOOM_MODEL_ID == qwen3.8-flash-next-nvfp4-dq6k-basalt ]] && (( STEELBLOOM_CHAT_MAX_CONTEXT > 262144 )); then
      # Use the smallest whole YaRN factor that covers the configured window.
      args+=(--rope-scaling yarn --rope-scale "$(( (STEELBLOOM_CHAT_MAX_CONTEXT + 262143) / 262144 ))")
    fi
    if [[ ${STEELBLOOM_BASALT_VISION:-0} == 1 ]]; then
      args+=(--vision dynamic)
    fi
    exec "$STEELBLOOM_ENGINE_HOME/bin/basalt" serve --python "$STEELBLOOM_ENGINE_HOME/.venv/bin/python" \
      --model "$STEELBLOOM_WEIGHTS" --alias "$STEELBLOOM_MODEL_ID" --host 127.0.0.1 --port 18098 "${args[@]}"
    ;;
  *)
    printf 'Unknown chat engine: %s\n' "$STEELBLOOM_ENGINE" >&2
    exit 1
    ;;
esac
