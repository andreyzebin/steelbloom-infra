"""Configuration shared by the scheduler and its OpenAI gateway."""
import json
import os
import re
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


def installed(profile, engine):
    """Only advertise a profile if all files needed by its engine are present."""
    if not isinstance(profile, dict) or profile.get("engine", "seppia") != engine:
        return False
    weights = profile.get("weights")
    if not isinstance(weights, list) or not weights or not all(
        isinstance(path, str) and Path(path).is_file() for path in weights
    ):
        return False
    if engine == "seppia":
        return bool(profile.get("kv_disk"))
    if not isinstance(profile.get("engine_home"), str) or not profile["engine_home"]:
        return False
    if engine == "llamacpp":
        binary = Path(profile["engine_home"]) / "llama-server"
        projector = profile.get("projector")
        cuda_lib = profile.get("cuda_lib")
        return (len(weights) == 1 and os.access(binary, os.X_OK)
                and isinstance(projector, str) and Path(projector).is_file()
                and isinstance(cuda_lib, str) and (Path(cuda_lib) / "libcudart.so.12").is_file()
                and type(profile.get("max_context")) is int and profile["max_context"] > 0)
    if engine == "basalt":
        home = Path(profile["engine_home"])
        cuda_lib = profile.get("cuda_lib")
        return (len(weights) == 1 and os.access(home / "bin/basalt", os.X_OK)
                and os.access(home / ".venv/bin/python", os.X_OK)
                and isinstance(cuda_lib, str) and (Path(cuda_lib) / "libcublas.so.13").is_file()
                and type(profile.get("max_context")) is int and profile["max_context"] > 0
                and profile.get("kv", "int8") in ("int8", "fp8", "fp16")
                and isinstance(profile.get("vision", False), bool))
    if "adapter" in profile:
        adapter = profile["adapter"]
        if not isinstance(adapter, str) or not Path(adapter).is_file():
            return False
    binary = Path(profile["engine_home"]) / "ninfer-serve"
    return (len(weights) <= 2 and binary.is_file() and os.access(binary, os.X_OK)
            and type(profile.get("max_context")) is int and profile["max_context"] > 0
            and profile.get("expert_residency") in (None, "device", "host", "disk")
            and isinstance(profile.get("vision", False), bool))


def chat_profiles(state):
    """Reserve default and Seppia IDs even while their weights are unavailable."""
    profiles = {}
    reserved = {CHAT_MODEL}
    for engine, filename in (("seppia", "chat-profiles.json"), ("ninfer", "ninfer-profiles.json"),
                             ("llamacpp", "llamacpp-profiles.json"), ("basalt", "basalt-profiles.json")):
        try:
            manifest = json.loads((state / filename).read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            break  # A broken catalog cannot claim IDs from a higher priority one.
        if not isinstance(manifest, dict):
            break
        for name, profile in manifest.items():
            if name in reserved or not re.fullmatch(r"[a-zA-Z0-9_./:-]+", name):
                continue
            reserved.add(name)
            if installed(profile, engine):
                profiles[name] = profile
    return profiles


def chat_settings(state):
    """The selected environment is also the rollback snapshot, independent of manifest updates."""
    try:
        return (state / "chat-profile.env").read_text()
    except FileNotFoundError:
        return None


def selected_profile(state):
    # Read both fields from the same atomic replacement, including older Seppia envs.
    settings = chat_settings(state)
    if settings is None:
        return CHAT_MODEL, "seppia"
    values = dict(line.split("=", 1) for line in settings.splitlines() if "=" in line)
    name = values.get("STEELBLOOM_MODEL_ID")
    engine = values.get("STEELBLOOM_ENGINE", "seppia")
    if not name or engine not in ("seppia", "ninfer", "llamacpp", "basalt"):
        raise RuntimeError("Invalid selected chat profile")
    return name, engine


def selected_chat(state):
    return selected_profile(state)[0]


def selected_engine(state):
    return selected_profile(state)[1]


def write_chat_settings(state, contents):
    target = state / "chat-profile.env"
    if contents is None:
        target.unlink(missing_ok=True)
        return
    with NamedTemporaryFile(mode="w", dir=state, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(contents)
            handle.flush()
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)


def select_chat(state, name):
    if name == CHAT_MODEL:
        write_chat_settings(state, None)
        return
    profile = chat_profiles(state)[name]
    weights = profile["weights"]
    values = {"STEELBLOOM_MODEL_ID": name, "STEELBLOOM_WEIGHTS": weights[0]}
    if "engine_home" in profile:
        values["STEELBLOOM_ENGINE_HOME"] = profile["engine_home"]
    engine = profile.get("engine", "seppia")
    if engine == "llamacpp":
        values.update(STEELBLOOM_ENGINE=engine, STEELBLOOM_CHAT_MAX_CONTEXT=profile["max_context"],
                      STEELBLOOM_LLAMA_PROJECTOR=profile["projector"], STEELBLOOM_LLAMA_CUDA_LIB=profile["cuda_lib"])
    elif engine == "basalt":
        values.update(STEELBLOOM_ENGINE=engine, STEELBLOOM_CHAT_MAX_CONTEXT=profile["max_context"],
                      STEELBLOOM_BASALT_CUDA_LIB=profile["cuda_lib"], STEELBLOOM_BASALT_KV=profile.get("kv", "int8"),
                      STEELBLOOM_BASALT_VISION=int(profile.get("vision", False)))
    elif engine == "ninfer":
        values["STEELBLOOM_ENGINE"] = "ninfer"
        values["STEELBLOOM_NINFER_MAX_CONTEXT"] = profile["max_context"]
        values["STEELBLOOM_NINFER_VISION"] = int(profile.get("vision", False))
        if len(weights) == 2:
            values["STEELBLOOM_NINFER_ENGRAM"] = weights[1]
        if "adapter" in profile:
            values["STEELBLOOM_NINFER_ADAPTER"] = profile["adapter"]
        if profile.get("expert_residency"):
            values["STEELBLOOM_NINFER_EXPERT_RESIDENCY"] = profile["expert_residency"]
    else:
        values["STEELBLOOM_KV_DISK"] = profile["kv_disk"]
        if "vram_budget" in profile:
            values["STEELBLOOM_VRAM_BUDGET"] = profile["vram_budget"]
        if "kv_idle_reclaim_ms" in profile:
            values["SEPPIA_KV_IDLE_RECLAIM_MS"] = profile["kv_idle_reclaim_ms"]

    lines = []
    for key, value in values.items():
        value = str(value)
        if any(c in value for c in ("\r", "\n", "\0")):
            raise RuntimeError(f"Invalid value in chat profile for {key}")
        if key in ("STEELBLOOM_WEIGHTS", "STEELBLOOM_ENGINE_HOME", "STEELBLOOM_KV_DISK",
                   "STEELBLOOM_NINFER_ENGRAM", "STEELBLOOM_NINFER_ADAPTER", "STEELBLOOM_VRAM_BUDGET",
                   "STEELBLOOM_LLAMA_PROJECTOR", "STEELBLOOM_LLAMA_CUDA_LIB", "STEELBLOOM_BASALT_CUDA_LIB"):
            value = json.dumps(value, ensure_ascii=False)
        lines.append(f"{key}={value}\n")
    write_chat_settings(state, "".join(lines))


def chat_probe_path(engine):
    return {"ninfer": "/v1/load", "basalt": "/v1/status"}.get(engine, "/health")


def chat_health(model, engine, payload):
    """Normalize native probes and require a matching identity before granting the GPU."""
    info = payload if isinstance(payload, dict) else {}
    counts = info.get("requests") if engine == "ninfer" else info
    if engine == "basalt":
        counts = info.get("concurrency")
    counts = counts if isinstance(counts, dict) else {}
    running, waiting = counts.get("running"), counts.get("waiting")
    if engine == "ninfer":
        required = (running, waiting, counts.get("admitted"))
        ready = all(type(value) is int and value >= 0 for value in required)
    elif engine == "basalt":
        activity = info.get("activity")
        waiting = counts.get("queued")
        in_flight = activity.get("in_flight") if isinstance(activity, dict) else None
        required = (running, waiting, counts.get("preempted"), in_flight)
        ready = (info.get("service") == "basalt" and info.get("loaded") is True
                 and info.get("loading") is False and info.get("asleep") is False
                 and all(type(value) is int and value >= 0 for value in required))
    else:
        required = (running, waiting)
        ready = engine == "seppia" and info.get("ready") is True
    ready = ready and info.get("model") == model
    idle = ready and all(type(value) is int and value == 0 for value in required)
    return {"model": model, "ready": ready, "idle": idle, "running": running, "waiting": waiting}


def inference_status(state):
    model, engine = selected_profile(state)
    return {**INFERENCE, "selected_model": model, "engine": engine,
            "models": [CHAT_MODEL, *chat_profiles(state)]}
