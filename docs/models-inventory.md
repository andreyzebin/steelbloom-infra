# Модели на сервере Steelbloom (10.42.0.51)

Все скачанные модели с пояснениями: зачем, откуда, где лежат.
Обновлено: 2026-12-28

## Активные модели

### 1. MiniMax H3 Video (официальные Comfy-Org)

**Зачем:** Топовая открытая видео-модель (33B dense, видео+аудио за один проход).
Профили планировщика: `minimax-h3-video`, `minimax-h3-video-fast`, `minimax-h3-video-turbo`.

**Откуда:** https://huggingface.co/Comfy-Org/MiniMax-H3
**Где:** `~/comfyui/h3-weights/` → симлинки в `~/comfyui/app/models/`

| Файл | Размер | Статус |
|------|--------|--------|
| `minimax_h3_fl2va_pruned_int8_convrot.safetensors` | 19.5 GB | ✅ |
| `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` | 14.6 GB | ✅ |
| `minimax_h3_video_vae_int8_convrot.safetensors` | 2.6 GB | ✅ |
| `minimax_h3_audio_vae_fp32.safetensors` | 0.6 GB | ✅ |
| `minimax_h3_latent_upscaler_3d_v1_bf16.safetensors` | 0.7 GB | ✅ |
| `minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors` | 1.9 GB | ✅ |

**Старые GGUF (для совместимости):**
- `minimax_h3_fl2va_pruned-Q8_0.gguf` (21.4 GB)
- `te-stock/qwen3vl_32b_minimax_h3-Q4_K_M.gguf` (18.2 GB)

---

### 2. MiniMax H3 Uncensored (MobiusDevelopment)

**Зачем:** Uncensored версия MiniMax H3 для видео без цензуры.
**Откуда:** https://huggingface.co/MobiusDevelopment/MiniMax-H3-Uncensored-Q4_K_M
**Где:** `~/comfyui/minimax-uncensored/`

| Файл | Размер | Статус |
|------|--------|--------|
| `minimax_h3_fl2va_pruned-Q4_K_M.gguf` | 11 420 663 904 | ✅ подключён symlink'ом в `diffusion_models/` |
| `Sakura-MiniMax-H3-TextEncoder-Uncensored-Q4_K_M.gguf` | 15 084 123 104 | ✅ подключён symlink'ом в `text_encoders/` |

**Профиль:** `minimax-h3-video-uncensored` (`status: experimental`) — копия графа
`minimax-h3-video` с заменой transformer'а и энкодера; turbo 8-step LoRA и VAE общие
с официальным профилем. Смоук пройден (1024×576, 107 кадров), пограничные промпты
не тестировались.

**Примечание:** Sakura-энкодер используется и в `minimax-h3-image-uncensored` (см.
секцию 8): для картинок uncensored-DiT не существует, там разцензурен только энкодер.
Text encoder — от webmp3/Sakura.

---

### 3. Qwen-Image-2.1 Uncensored (chatrlabs)

**Зачем:** Топовая uncensored модель генерации изображений. Хорошая консистентность
персонажей/объектов, поддержка редактирования. Профиль: `qwen-image`.
**Откуда:** https://huggingface.co/chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized
**Где:** `~/comfyui/qwen-image/`

| Файл | Размер | Статус |
|------|--------|--------|
| `qwen-image-2.1-step90000-Q5_K_M.gguf` | 4.9 GB | ✅ |
| `chatrlabs-omni-turbo-8step-fp32.safetensors` (LoRA) | 641 MB | ✅ |

**Text encoder + VAE** от Comfy-Org: `~/comfyui/qwen-image/`
- `qwen3vl_8b_int8_convrot.safetensors` (9.35 GB) — 🟡 перекачивается (был битый)
- `qwen_image_2.1_vae_bf16.safetensors` (645 MB) — ✅

---

### 4. Noct-Q V4 (Noctaluna)

**Зачем:** Merge-версия Qwen-Image для фотореализма. Uncensored.
**Откуда:** https://huggingface.co/Noctaluna/Noct-Q-Uncensored-Qwen-Image-2.1
**Где:** `~/comfyui/noct-q/`

| Файл | Размер | Статус |
|------|--------|--------|
| `NoctQ_V4_int8_convrot.safetensors` | 6.8 GB | ✅ |

**Примечание:** Это diffusion model (int8_convrot формат), совместима с Qwen-Image workflow.

---

### 5. MOSS Image NSFW LoRA

**Зачем:** LoRA для NSFW генерации поверх Qwen-Image.
**Откуда:** https://huggingface.co/axiomofmind/MOSS-Image-NSFW-Uncensored-LoRA
**Где:** `~/comfyui/moss-image/`

| Файл | Размер | Статус |
|------|--------|--------|
| `MOSS-Image-NSFW-Uncensored-LoRA-ComfyUI.safetensors` | 71 MB | ✅ |

---

### 6. LTX 2.5 — удалена 2026-12-28

Профили `ltx-video` и `ltx-image-to-video` убраны вместе с весами: два профиля на 36 GB,
ни одного прогона за всё время. Текст-в-видео больше недоступен — оставшиеся видео-профили
анимируют поданный кадр.

---

### 7. Ming Image 0.2 — удалена 2026-12-28

Профиль `ming-image` убран вместе с весами (~16 GB). Design-модель под UI и плакаты,
задачи не закрывала.

---

### 8. MiniMax H3 Image w4a8 (уже стояла)

**Зачем:** Изображения от MiniMax. Профиль: `minimax-h3-image`.
**Где:** `~/comfyui/app/models/diffusion_models/`

| Файл | Размер |
|------|--------|
| `minimax_h3_image_pruned_w4a8.safetensors` | 12 GB |

**Экспериментальный вариант:** профиль `minimax-h3-image-uncensored` — тот же официальный
DiT, но вместо штатного энкодера `qwen3vl_32b_minimax_h3-Q4_K_M.gguf` используется
`Sakura-MiniMax-H3-TextEncoder-Uncensored-Q4_K_M.gguf` (см. секцию 2). Отдельного
uncensored DiT для картинок не существует: лицензия MiniMax-H3-Image запрещает обход
guardrails, и «uncensored image»-решения в сообществе — это всегда официальный DiT +
abliterated текстовый энкодер. Помечен `status: experimental` в `workflows.json`:
снят фильтр только с энкодера промпта, поведение DiT не проверялось систематически.

---

### 9. Qwen4 35B A3B (чат-модель Steelbloom)

**Зачем:** Основная чат-модель планировщика (мультимодальная, vision).
**Где:** `~/llm-eval/qwen4/ista/models/`

---

## Удалённые модели

| Модель | Причина удаления |
|--------|------------------|
| Wan 2.1 (Comfy-Org) | Устарела, нет uncensored версий |
| Wan 2.2 GGUF (benANONYMOUS) | Дубликат, старая community finetune |
| FLUX.2 Klein | Отказались, переход на Qwen-Image |

---

## Структура папок

```
~/comfyui/
├── app/models/           # ComfyUI models (симлинки)
│   ├── diffusion_models/
│   ├── text_encoders/
│   ├── vae/
│   └── loras/
├── h3-weights/           # MiniMax H3 official
├── qwen-image/           # Qwen-Image-2.1 + text encoder + VAE
├── noct-q/               # Noct-Q V4
├── minimax-uncensored/   # MiniMax H3 Uncensored GGUF
├── moss-image/           # MOSS LoRA
└── wheelhouse/           # Python wheels (кэш)
```

---

## Как пользоваться

Все модели раскатаются через планировщик Steelbloom (MCP `steelbloom` или HTTP `:18198`).
Профили: `~/repos/steelbloom-infra/server/gpu/workflows.json`.

После добавления новой модели:
1. Скачать в соответствующую папку
2. Создать симлинк в `~/comfyui/app/models/<type>/`
3. Добавить workflow JSON в `server/gpu/`
4. Зарегистрировать профиль в `workflows.json`
5. Задеплоить: `ansible-gpu.yml`