"""Fixed-origin DeepSeek requests with a server-only credential."""

import httpx
from .config import settings

DEEPSEEK_API = "https://api.deepseek.com"
BROADCAST_MODEL = "deepseek-v4-flash"


def is_broadcast_preset(endpoint, model):
    return (
        model in {BROADCAST_MODEL, "deepseek-flash"}
        and endpoint.rstrip("/") in {DEEPSEEK_API, DEEPSEEK_API + "/v1"}
    )


def credential():
    return (
        settings.deepseek_api_key.get_secret_value()
        or settings.activity_llm_api_key.get_secret_value()
    )


async def complete(messages, output, model, *, json_object=False, timeout=90):
    key = credential()
    if not key:
        raise ValueError("尚未配置 DeepSeek 服务端密钥")
    data = {
        "model": model,
        "messages": messages,
        "max_tokens": output,
        "temperature": 0.2,
        "thinking": {"type": "disabled"},
    }
    if json_object:
        data["response_format"] = {"type": "json_object"}
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        response = await client.post(
            DEEPSEEK_API + "/chat/completions",
            headers={"Authorization": "Bearer " + key},
            json=data,
        )
        response.raise_for_status()
        payload = response.json()
    return payload, payload.get("model") or model
