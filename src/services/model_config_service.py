# -*- coding: utf-8 -*-
"""服务层：模型供应商凭据配置（凭据读写的唯一入口）

存在理由：这套读写曾在两个入口各实现一遍，而安全改造只做了一半——
一边落盘加密（api_key_enc），另一边读到密文不解密，于是用户配好的 Key
在那里静默失效。凭据逻辑只要复制两份，就必然分叉。

统一走本模块：写盘必加密、读盘必解密、明文 Key 永不落盘。
"""
import copy
import json
import os

from src.utils.logger import get_logger

_log = get_logger("model_config_service")

_DEFAULT_LLM_PARAMS = {"temperature": 0.3, "max_tokens": 2048, "timeout": 60, "stream": False}
_OPENAI_COMPAT_FMT = "OpenAI 兼容 (/v1/chat/completions)"

# 主流 OpenAI 兼容供应商预设（单一真相源，经 GET /api/providers 只读下发，不写入用户配置）
PRESET_PROVIDERS = (
    {
        "id": "deepseek-official",
        "name": "DeepSeek 官方",
        "base_url": "https://api.deepseek.com/v1",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["deepseek-flash", "deepseek-v4-pro"],
    },
    {
        "id": "dashscope-qwen",
        "name": "通义千问（百炼）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["qwen-plus", "qwen-max", "qwen4-max"],
    },
    {
        "id": "zhipu-glm",
        "name": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["glm-5.3", "glm-5.3-flash", "glm-5.4"],
    },
    {
        "id": "moonshot-kimi",
        "name": "Kimi（国内）",
        "base_url": "https://api.moonshot.cn/v1",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"],
    },
    {
        "id": "siliconflow",
        "name": "硅基流动",
        "base_url": "https://api.siliconflow.cn/v1",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["deepseek-ai/DeepSeek-V4.1-Flash-1214", "Qwen/Qwen4-Max", "Qwen/Qwen3.8-27B"],
    },
    {
        "id": "volcengine-ark",
        "name": "火山方舟（豆包）",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["doubao-seed-2-1-pro-260628", "doubao-seed-2-1-turbo-260628"],
    },
    {
        "id": "minimax-cn",
        "name": "MiniMax",
        "base_url": "https://api.minimaxi.com/v1",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["MiniMax-M4", "MiniMax-M4-Highspeed"],
    },
    {
        "id": "openai-official",
        "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["gpt-6.2-sol", "gpt-6.3-astra", "gpt-6-luna"],
    },
    {
        "id": "google-gemini",
        "name": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["gemini-4-hydrogen", "gemini-4-neon", "gemini-3.8-flash"],
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["openrouter/auto", "openai/gpt-6.2-sol", "google/gemini-4-hydrogen"],
    },
)


def get_preset_providers() -> list[dict]:
    """返回预设供应商深拷贝，避免调用方误改模块级常量。"""
    return [copy.deepcopy(p) for p in PRESET_PROVIDERS]


def _default_providers():
    return [{
        "id": "deepseek-official",
        "name": "DeepSeek 官方",
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "api_format": _OPENAI_COMPAT_FMT,
        "models": ["deepseek-chat", "deepseek-reasoner"],
    }]


def load_model_config(path: str) -> dict:
    """读取模型供应商配置；自动解密 api_key_enc → api_key（内存态明文）。"""
    import auth as auth_mod  # backend/auth.py（backend 目录在 sys.path 中）

    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data.get("providers"), list) and data["providers"]:
                for _p in data["providers"]:
                    _enc = _p.pop("api_key_enc", None)
                    if _enc and not _p.get("api_key"):
                        _p["api_key"] = auth_mod.decrypt_key(_enc)
                return data
        except Exception:
            _log.warning("模型配置文件读取失败，使用默认配置", exc_info=True)
    return {"providers": _default_providers(), "active_id": "deepseek-official",
            "llm_params": dict(_DEFAULT_LLM_PARAMS)}


def save_model_config(path: str, state: dict) -> None:
    """保存模型供应商配置；api_key 以 Fernet 加密为 api_key_enc 落盘（明文 Key 永不落盘）。"""
    import auth as auth_mod

    safe = copy.deepcopy(state)
    for _p in safe.get("providers", []):
        if _p.get("api_key"):
            _p["api_key_enc"] = auth_mod.encrypt_key(_p.pop("api_key"))
        else:
            _p.pop("api_key", None)
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(safe, f, ensure_ascii=False, indent=2)
