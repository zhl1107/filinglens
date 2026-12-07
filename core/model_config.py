"""Local model configuration; public status never contains credentials."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from urllib.parse import urlsplit

CONFIG_PATH = Path(__file__).resolve().parents[1] / "model.local"
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
_LOCK = threading.RLock()
_ENV_NAMES = ("FILINGLENS_LLM_BASE_URL", "FILINGLENS_LLM_MODEL", "FILINGLENS_LLM_API_KEY", "DEEPSEEK_API_KEY")


def validate(config: dict) -> dict:
    if not isinstance(config, dict):
        raise ValueError("模型配置格式不正确。")
    base = str(config.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[:-len("/chat/completions")]
    parts = urlsplit(base)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if (not parts.hostname or parts.username or parts.password or parts.query or parts.fragment
            or not (parts.scheme == "https" or (parts.scheme == "http" and local))):
        raise ValueError("接口地址须使用 HTTPS；本机模型可使用 http://127.0.0.1。")
    model = str(config.get("model") or DEFAULT_MODEL).strip()
    key = str(config.get("api_key") or "").strip()
    if not model or len(model) > 200 or any(c.isspace() for c in model):
        raise ValueError("请填写有效的模型名称。")
    if len(key) > 4096 or any(c.isspace() for c in key):
        raise ValueError("API Key 格式不正确，请检查是否包含空格或换行。")
    return {"base_url": base, "model": model, "api_key": key}


def uses_environment() -> bool:
    return any(os.environ.get(name, "").strip() for name in _ENV_NAMES)


def current() -> dict:
    with _LOCK:
        saved = {}
        if CONFIG_PATH.exists():
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if uses_environment():
            saved = {"base_url": os.environ.get("FILINGLENS_LLM_BASE_URL") or DEFAULT_BASE_URL,
                     "model": os.environ.get("FILINGLENS_LLM_MODEL") or DEFAULT_MODEL,
                     "api_key": os.environ.get("FILINGLENS_LLM_API_KEY") or os.environ.get("DEEPSEEK_API_KEY", "")}
        return validate(saved)


def ready(config: dict) -> bool:
    return bool(config["api_key"]) or urlsplit(config["base_url"]).hostname in ("localhost", "127.0.0.1", "::1")


def public_status() -> dict:
    try:
        config = current()
        return {"configured": ready(config), "base_url": config["base_url"], "model": config["model"],
                "has_api_key": bool(config["api_key"]), "source": "environment" if uses_environment() else "local",
                "error": None}
    except (ValueError, OSError):
        return {"configured": False, "base_url": DEFAULT_BASE_URL, "model": DEFAULT_MODEL,
                "has_api_key": False, "source": "local", "error": "本机模型配置无效，请重新填写并测试保存。"}


def candidate(payload: dict) -> dict:
    if uses_environment():
        raise ValueError("正在使用环境变量中的模型配置，请修改环境变量后重启服务。")
    try:
        existing = current()
    except (ValueError, OSError):
        existing = validate({})
    result = validate(payload)
    if not result["api_key"] and result["base_url"] == existing["base_url"]:
        result["api_key"] = existing["api_key"]
    if not ready(result):
        raise ValueError("请填写模型服务的 API Key；留空仅可保留同一接口已保存的密钥。")
    return result


def save(config: dict) -> None:
    config = validate(config)
    with _LOCK:
        temporary = CONFIG_PATH.with_suffix(".tmp.local")
        try:
            temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, CONFIG_PATH)
        finally:
            temporary.unlink(missing_ok=True)
