#!/bin/bash
# Скачивание официальных моделей Comfy-Org/MiniMax-H3 для нового workflow
set -euo pipefail

HF_BASE="https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main"
MODELS_DIR="$HOME/comfyui/app/models"
BANK="$HOME/comfyui/h3-weights"

echo "=== Скачивание официальных моделей MiniMax H3 ==="

# 1. Основной diffusion model (int8_convrot, 19.53 GB)
echo "[1/5] minimax_h3_fl2va_pruned_int8_convrot.safetensors (19.53 GB)..."
if [ ! -f "$BANK/minimax_h3_fl2va_pruned_int8_convrot.safetensors" ]; then
    wget -c -O "$BANK/minimax_h3_fl2va_pruned_int8_convrot.safetensors" \
        "$HF_BASE/diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors"
fi
ln -sf "$BANK/minimax_h3_fl2va_pruned_int8_convrot.safetensors" \
    "$MODELS_DIR/diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors"

# 2. Text encoder nvfp4_awq (14.61 GB) - уже частично скачан как .part
echo "[2/5] qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors (14.61 GB)..."
if [ ! -f "$BANK/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors" ]; then
    wget -c -O "$BANK/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors" \
        "$HF_BASE/text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
fi
ln -sf "$BANK/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors" \
    "$MODELS_DIR/text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"

# 3. Video VAE int8_convrot (2.62 GB)
echo "[3/5] minimax_h3_video_vae_int8_convrot.safetensors (2.62 GB)..."
if [ ! -f "$BANK/minimax_h3_video_vae_int8_convrot.safetensors" ]; then
    wget -c -O "$BANK/minimax_h3_video_vae_int8_convrot.safetensors" \
        "$HF_BASE/vae/minimax_h3_video_vae_int8_convrot.safetensors"
fi
ln -sf "$BANK/minimax_h3_video_vae_int8_convrot.safetensors" \
    "$MODELS_DIR/vae/minimax_h3_video_vae_int8_convrot.safetensors"

# 4. Latent upscaler (691 MB)
echo "[4/5] minimax_h3_latent_upscaler_3d_v1_bf16.safetensors (691 MB)..."
mkdir -p "$MODELS_DIR/latent_upscale_models"
if [ ! -f "$BANK/minimax_h3_latent_upscaler_3d_v1_bf16.safetensors" ]; then
    wget -c -O "$BANK/minimax_h3_latent_upscaler_3d_v1_bf16.safetensors" \
        "$HF_BASE/latent_upscale_models/minimax_h3_latent_upscaler_3d_v1_bf16.safetensors"
fi
ln -sf "$BANK/minimax_h3_latent_upscaler_3d_v1_bf16.safetensors" \
    "$MODELS_DIR/latent_upscale_models/minimax_h3_latent_upscaler_3d_v1_bf16.safetensors"

# 5. 4-step turbo LoRA (1.82 GB) - опционально
echo "[5/5] minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors (1.82 GB)..."
if [ ! -f "$BANK/minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors" ]; then
    wget -c -O "$BANK/minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors" \
        "$HF_BASE/loras/minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors"
fi
ln -sf "$BANK/minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors" \
    "$MODELS_DIR/loras/minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors"

echo ""
echo "=== Проверка размера файлов ==="
ls -lh "$BANK"/minimax_h3_* "$BANK"/qwen3vl_32b_minimax_h3_nvfp4* 2>/dev/null

echo ""
echo "=== Готово! Запустите: bash $0 для продолжения ==="