"""Configuration shared by the scheduler and its OpenAI gateway."""
import os
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

CHAT_MODEL = os.environ.get("STEELBLOOM_CHAT_MODEL", "qwen4-35b-a3b")
CHAT_UNIT = os.environ.get("STEELBLOOM_CHAT_UNIT", "steelbloom-qwen4-ista-long.service")
CHAT_URL = os.environ.get("STEELBLOOM_CHAT_URL", "http://127.0.0.1:18098").rstrip("/")
CHAT_ADDRESS = urlsplit(CHAT_URL).netloc
CHAT_ADMIN_URL = os.environ.get("STEELBLOOM_CHAT_ADMIN_URL", "http://127.0.0.1:18099").rstrip("/")

INFERENCE = {"model": CHAT_MODEL, "managed_by": "steelbloom", "api": "/v1",
             "status": "/api/v1/status", "routes": ["/v1/chat/completions", "/v1/responses"]}


def chat_profiles(state):
    """Return installed alternate profiles. The default keeps its original ID."""
    manifest = state / "chat-profiles.json"
    try:
        profiles = json.loads(manifest.read_text())
    except FileNotFoundError:
        return {}
    return {
        name: profile
        for name, profile in profiles.items()
        if all(Path(path).is_file() for path in profile["weights"])
    }


def selected_chat(state):
    try:
        first = (state / "chat-profile.env").read_text().splitlines()[0]
    except FileNotFoundError:
        return CHAT_MODEL
    return first.removeprefix("STEELBLOOM_MODEL_ID=")


def select_chat(state, name):
    settings = state / "chat-profile.env"
    if name == CHAT_MODEL:
        settings.unlink(missing_ok=True)
        return
    profile = chat_profiles(state)[name]
    with NamedTemporaryFile(mode="w", dir=state, delete=False) as handle:
        handle.write(f"STEELBLOOM_MODEL_ID={name}\n")
        for key, path in (("WEIGHTS", profile["weights"][0]), ("KV_DISK", profile["kv_disk"])):
            handle.write(f'STEELBLOOM_{key}="{path}"\n')
        if "vram_budget" in profile:
            handle.write(f'STEELBLOOM_VRAM_BUDGET="{profile["vram_budget"]}"\n')
        if "engine_home" in profile:
            handle.write(f'STEELBLOOM_ENGINE_HOME="{profile["engine_home"]}"\n')
        if "kv_idle_reclaim_ms" in profile:
            handle.write(f'SEPPIA_KV_IDLE_RECLAIM_MS={profile["kv_idle_reclaim_ms"]}\n')
    Path(handle.name).replace(settings)


def inference_status(state):
    return {**INFERENCE, "selected_model": selected_chat(state), "models": [CHAT_MODEL, *chat_profiles(state)]}
