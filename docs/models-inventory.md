# Модели на сервере Steelbloom

Все скачанные модели с пояснениями: зачем, откуда, где лежат.
Обновлено 29 декабря 2026.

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

## Чатовые профили

| ID профиля | Движок | Окно сервера | Порог OpenCode | Веса |
|---|---|---:|---:|---|
| `qwen4-35b-a3b` | Seppia | 1 048 576 | 262 144 | Qwen4 GSQ‑RCO IQ3_XXS |
| `qwen4-35b-a3b-gsq-q4` | Seppia | 1 048 576 | 262 144 | Qwen4 GSQ‑RCO Q4_K_S, основной профиль ноутбука |
| `muse-glimmer-30b-iq3xxs` | NInfer | 262 144 | 131 072 | Glimmer IQ3_XXS |
| `muse-glimmer-30b-iq3xxs-openuncensored` | NInfer | 262 144 | 131 072 | Glimmer IQ3_XXS с адаптером 7,79 МБ |
| `mistral-nano-95b-stq3bit` | NInfer | 524 288 | 262 144 | Mistral 5 Nano OrbitQuant STQ 3-bit, эксперты в RAM |
| `mistral-nano-95b-mxfp4` | NInfer | 524 288 | 262 144 | Mistral 5 Nano MXFP4, эксперты в RAM |
| `mistral-nano-95b-mxfp4-openuncensored` | NInfer | 524 288 | 262 144 | Mistral MXFP4 с адаптером 1,85 МБ, эксперты в RAM |

Порог OpenCode задаёт момент автоматической сводки истории. Он учитывает инструкции, схемы инструментов и сообщения. [Выбор окна и порога](gpu-handoff.md#выбор-окна-и-порога)

Все семь профилей проверены на чтении PNG-вложения через шлюз. Оба Qwen, оба Glimmer и Mistral MXFP4 OpenUncensored отдельно проверены с вложением из OpenCode. Профили с адаптером используют те же файлы базовых весов. [Проверка зрения и адаптеров](scheduler-integration.md#open-code-catalog)

Экспериментальный профиль `qwen3.8-flash-next-nvfp4-dq6k-basalt` использует пакет Basalt NVFP4 DQ6_K с таблицей эмбеддингов на NVMe и INT8 KV. Рабочее окно Basalt и OpenCode составляет 262 144 токена. YaRN выключен. На RTX 3090 проверен короткий ответ через шлюз. При общем резерве OpenCode 25% порог компакции этого профиля составляет 196 608 токенов. На исходном окне 131 072 токена проверены вызов инструмента и продолжение после его результата. В эксперименте с окном 524 288 токенов и YaRN ×2 запрос на 275 058 входных токенов вернул код из начала текста за 75,8 с. [Пакет весов](https://huggingface.co/jesdga/Qwen3.8-Flash-Next-Basalt)

Ревизии, размер и SHA‑256 весов NInfer перечислены в [каталоге Ansible](../ansible/vars/ninfer.yml). Профиль `deepseek-v4.1-flash-iq1m` описан там же и пока отсутствует в живом каталоге установки. Основной файл проверен, таблица Engram не прошла SHA‑256, восстановление на паузе.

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

Рабочий каталог чата показывает `GET /v1/models`. Каталог задач и действий показывает `GET /api/v1/models`. Оба доступны через шлюз планировщика на локальном порту 18198. Для чата используй OpenAI-совместимый API, для задач и действий — MCP `steelbloom` или HTTP API. Добавление профиля, проверка и раскатка описаны в [руководстве по интеграции](scheduler-integration.md).
