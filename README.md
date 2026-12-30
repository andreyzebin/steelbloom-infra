# Steelbloom

Steelbloom превращает Linux-машину с одной NVIDIA GPU в сервер для локальной LLM, изображений и видео. Ноутбук хранит диалоги и запускает OpenCode или другой harness. Сервер выполняет запросы, хранит очередь и выдаёт артефакты через один локальный шлюз.

## Что здесь есть

| Компонент | Назначение |
|---|---|
| OpenAI-совместимый шлюз | `/v1/models`, `/v1/chat/completions` и `/v1/responses` для локальных Seppia и NInfer |
| Планировщик | Очередь в SQLite, идемпотентная отправка задач, отмена, статус и скачивание результатов |
| GPU | Чат и ComfyUI работают по очереди. Планировщик освобождает GPU при смене нагрузки и умеет сохранять KV-кэш профилей Seppia |
| Генерация | Qwen Image, MiniMax H3 Image и MiniMax H3 Video. Каталог публикует схемы входных параметров, включая референсы |
| OpenCode | MCP для задач, TUI-индикатор прогресса и префилла, отмена рендера, доставка результата в исходную сессию |
| Развёртывание | Ansible собирает каталог релиза, проверяет копию базы и переключает worker после текущей работы |

```mermaid
flowchart LR
    Client["OpenCode / CLI / SDK"] -->|SSH-туннель| Gateway["Steelbloom API"]
    Gateway --> Queue["Планировщик и SQLite"]
    Queue --> Chat["Seppia / NInfer"]
    Queue --> Comfy["ComfyUI / медиа"]
    Chat --> GPU["Одна NVIDIA GPU"]
    Comfy --> GPU
```

## 1. Подготовить сервер

Проверенная основа — Ubuntu Server, systemd и RTX 3090 с 24 ГиБ VRAM. Нужны рабочий драйвер NVIDIA, обычный пользователь с SSH и доступом к пользовательскому systemd, установленный Seppia и настроенная ComfyUI. Playbook разворачивает планировщик вокруг этих компонентов. Веса и движки нужно подготовить отдельно.

1. Установи Ubuntu Server, включи OpenSSH и проверь вход по ключу. Для работы без локальной сессии включи linger для серверного пользователя командой `loginctl enable-linger "$USER"` на сервере. Проверки базовых пакетов и обновлений собраны в `server/bootstrap.sh --check`.
2. Запусти `nvidia-smi` и проверь, что драйвер видит карту. Для установки и проверки Ubuntu подходит официальный образ с проверенной контрольной суммой. [Образы Ubuntu Server](https://ubuntu.com/download/server)
3. Подготовь дерево Seppia в `~/llm-eval/qwen4/ista`. Worker ожидает `seppia/bin/seppia`, каталог `models` с моделью GSQ-RCO IQ3_XXS и каталог `dflash2` с drafter. В `server/gpu/steelbloom-qwen4-ista-long.service` указаны параметры запуска и полные имена файлов относительно домашнего каталога.
4. Подготовь ComfyUI под пользовательской службой `steelbloom-comfyui.service`. Планировщик ожидает порт `8188` на loopback и рабочее дерево `~/comfyui/app`. Имена моделей и узлы для каждого профиля заданы в JSON-графах из `server/gpu`. Начни с одного рабочего графа и проверь его до подключения очереди.
5. Если между устройствами используется прямой Ethernet, `laptop/direct.sh ИНТЕРФЕЙС` настраивает профиль NetworkManager с DHCP и раздачей. При подключении через роутер сценарий не требуется.

## 2. Настроить локальные параметры и раскатить

```bash
cp .env.example .env
chmod 600 .env
cp ansible/inventory.ini ansible/inventory.local.ini
chmod 600 ansible/inventory.local.ini
```

В `.env` укажи свой `STEELBLOOM_SSH_HOST` в формате `пользователь@адрес`. В `ansible/inventory.local.ini` подставь тот же адрес и имя пользователя. Пример использует адреса из сети документации. Оба локальных файла игнорируются Git. Подключение из CLI и systemd использует локальную настройку. Приватные ключи хранятся в SSH-агенте или в обычном каталоге SSH.

```bash
uvx --from ansible-core ansible-playbook \
  -i ansible/inventory.local.ini ansible/gpu.yml \
  --ssh-common-args='-o IdentitiesOnly=yes -o StrictHostKeyChecking=yes'
```

Playbook устанавливает worker, закреплённый NVIDIA checkpoint-инструмент, supervisor ComfyUI и эталонный профиль Qwen. Для сравнения квантов отдельно запусти тот же playbook с `--tags qwen_q4_weights`. Он проверит SHA-256 весов GSQ-RCO Q4_K_S и подключит общую PLE-таблицу. Профиль `qwen4-35b-a3b-gsq-q4` появится в каталоге после установки обоих файлов модели.

На ноутбуке подними туннель и проверь шлюз из другого терминала:

```bash
./laptop/gpu-tunnel.sh
curl -fsS http://127.0.0.1:18198/health
curl -fsS http://127.0.0.1:18198/v1/models
curl -fsS http://127.0.0.1:18198/api/v1/status
```

Порт шлюза остаётся на loopback. Удалённый доступ обеспечивает SSH. Для пользователя systemd можно установить `laptop/steelbloom-ssh-tunnel.service`. Если рабочая копия находится вне `~/repos/steelbloom-infra`, исправь путь в `ExecStart`.

## 3. Проверить работу

Обычный чат отправляется через OpenAI-совместимый API:

```bash
curl -fsS http://127.0.0.1:18198/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "qwen4-35b-a3b",
    "messages": [{"role":"user","content":"Ответь одним словом: готов."}],
    "max_tokens": 16,
    "reasoning_effort": "off"
  }'
```

Каталог и пример фонового задания:

```bash
curl -fsS http://127.0.0.1:18198/api/v1/models
curl -fsS http://127.0.0.1:18198/api/v1/jobs \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: image-demo-01' \
  -d '{"model":"qwen-image","input":{"prompt":"A ceramic cup on a white table in daylight"}}'
curl -fsS 'http://127.0.0.1:18198/api/v1/jobs/image-demo-01?wait=25'
```

При повторе с тем же ключом и параметрами вернётся исходное задание. Для новой генерации используй новый ключ. Ответ ожидания может быть промежуточным. После успеха скачай файл по `href` из `artifacts`.

## OpenCode

Подключи OpenAI-совместимый провайдер к `http://127.0.0.1:18198/v1`. Для OpenCode 2 пакет провайдера — `@opencode/ai/providers/openai-compatible`. Объяви в `providers.steelbloom.models` модели из `GET /v1/models` на шлюзе. Для меню только с локальными моделями добавь правила `provider.use` из руководства. После правки выполни `opencode reload` или переоткрой отдельный процесс OpenCode, затем проверь `opencode models`. Если провайдер требует ключ, передай локальную строку через переменную окружения. Она служит параметром клиента, доступ к серверу даёт SSH. [Настройка OpenCode](docs/scheduler-integration.md#open-code-catalog)

Проверенные чатовые семейства — Qwen4 через Seppia, Glimmer и Mistral Nano через NInfer. В каталоге есть отдельные профили Glimmer и Mistral MXFP4 с адаптерами OpenUncensored. Все семь проверенных профилей получают изображения. Задания генерации идут через MCP `steelbloom`. [Профили, окна и результаты проверок](docs/models-inventory.md#чатовые-профили)

Автокомпакция OpenCode начинается у Glimmer около 128K при серверном окне 256K. Для Mistral порог составляет 256K при окне 512K. Для обоих Qwen4 порог составляет 256K, а через API движок поддерживает окно 1M. Модель готовит заголовок и сводку в той же сессии. [Настройка клиента](docs/scheduler-integration.md#open-code-catalog) · [Обоснование порогов и замеры](docs/gpu-handoff.md#выбор-окна-и-порога)

Для работы со скиллом `model-ops` запусти OpenCode в корне этого репозитория.

```bash
opencode /путь/к/steelbloom-infra
```

| Что подключить | Где задать |
|---|---|
| MCP `laptop/gpu-mcp.py` | `opencode.json`, команда локального stdio-сервера `uv run --script /абсолютный/путь/laptop/gpu-mcp.py` |
| Серверный плагин `laptop/opencode-continuation` | `opencode.json` → `plugins`. Параметры `apiUrl=http://127.0.0.1:18198/api/v1` и `providerID` текущего провайдера. `compactionThinkingBudget=1024` ограничивает рассуждение NInfer при составлении сводки |
| TUI-плагин `laptop/opencode-progress` | `cli.json` → `plugins`. Параметр `statusUrl=http://127.0.0.1:18198/api/v1/status` |

В обоих списках плагинов `package` указывает на абсолютный путь к каталогу, параметры передаются в `options`. В `permissions` установи `ask` для `steelbloom_run_job`, `steelbloom_submit_job`, `steelbloom_cancel_job` и `steelbloom_retry_job`. После подключения плагинов открой OpenCode заново. Полный контракт описан в [документации планировщика](docs/gpu-handoff.md).

- **Занятость GPU и прогресс.** Строка над вводом показывает целевую модель при переключении, активную LLM при ответе или этап рендера и оценку оставшегося времени. Если активная LLM отличается от модели открытой сессии, строка показывает «другая LLM». При префилле Seppia видны обработанные токены. «Префилл с нуля» появляется после подтверждения нулевого попадания в KV.
- **Фоновая задача.** Хост сам наблюдает за задачей. Успех возвращает результат в исходную сессию, ошибка или отмена сохраняются без автоматического вызова модели.
- **Отмена.** Команда «Отменить текущую задачу Steelbloom» в палитре работает напрямую через планировщик. После подтверждения остановки он возвращает GPU и публикует `cancelled`.
- **Короткий вопрос.** `/gpu` отправляет отдельный запрос без полной истории чата. При включённом и доступном окне планировщик ждёт минимум 30 секунд работы рендера, даёт один короткий ответ и возвращает GPU сразу по его окончании. Включай окна через `gpu_auto_window_models` только для проверенных графов. На тесте LTX Image-to-Video полная пауза заняла около 15 секунд, после чего ComfyUI продолжила тот же рендер. Для H3 Fast контроль показал нехватку доступной закрепляемой RAM при запуске чата после checkpoint.

## Эксплуатация

Серверные логи:

```bash
journalctl --user -u steelbloom-gpu-worker -u steelbloom-qwen4-ista-long -u steelbloom-comfyui -f
```

SQLite и KV-кэш находятся под домашним каталогом серверного пользователя. Релизы worker версионируются по содержимому. При штатном обновлении worker освобождает GPU после активного задания. Новый релиз подхватывает фоновую очередь из SQLite, а ожидающие чат-запросы могут повториться через клиент. Перед обновлением supervisor убедись, что в ComfyUI нет работы.

Эффективность чат-очереди оцениваем по времени смен, ожиданию готовности и таймаутам каждого профиля. Доля смен считается от времени переключений и обслуживания чат-запросов. Сравнения очереди используют одинаковые модели и кванты. [Методика и контрольный замер](docs/gpu-handoff.md#как-считать-оверхед-и-принимать-решение)

Для настройки Wake-on-LAN и управляемого выключения смотри [управление питанием](docs/power-control.md). Оно устанавливается отдельно и требует выделенного ключа. Для лёгкого CPU-чата есть `server/install-cpu-chat.sh` и `laptop/chat.sh setup`.

Локальные тесты:

```bash
python3 -m unittest discover -s server/gpu -p 'test_*.py'
python3 -m unittest discover -s laptop -p 'test_*.py'
```

Эти тесты проверяют протоколы и состояние планировщика. Живую проверку checkpoint делай отдельно для каждой связки видеомодели, графа и чат-профиля.

## Документация

- [GPU, HTTP API, MCP, установка и контрольные замеры](docs/gpu-handoff.md)
- [Добавление модели или движка в планировщик](docs/scheduler-integration.md)
- [Скилл Model Ops для агента](.agents/skills/model-ops/SKILL.md)
- [Хранилище референсов и рабочие пространства](docs/workspace-api-design.md)
- [Локальное питание и Wake-on-LAN](docs/power-control.md)
- [Шаблон инструкций для OpenCode](laptop/opencode-steelbloom-agents.md)
