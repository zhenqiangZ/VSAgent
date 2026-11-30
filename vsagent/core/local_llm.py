from __future__ import annotations

import json
import os
import uuid

from .connection import connection_path_for, load_connection
from .session_manager import default_state_path

DEFAULT_URL = "http://127.0.0.1:8001"
DEFAULT_MODEL = "local"
DEFAULT_TIMEOUT = 30.0
OPENCODE_HOST = "opencode.ai"

URL_ENV = "VSA_LOCAL_LLM_URL"
MODEL_ENV = "VSA_LOCAL_LLM_MODEL"
TIMEOUT_ENV = "VSA_LOCAL_LLM_TIMEOUT"


def endpoint() -> str:
    """优先取 connection.toml 的 base_url；没有连接配置时退回本地变量。"""
    connection = _connection()
    if connection is not None:
        return connection.base_url
    return (os.environ.get(URL_ENV) or "").strip() or DEFAULT_URL


def model_name() -> str:
    """模型名与 agent 共用 connection.toml；没有连接配置时退回本地变量。"""
    connection = _connection()
    if connection is not None:
        return connection.model
    return (os.environ.get(MODEL_ENV) or "").strip() or DEFAULT_MODEL


def api_key() -> str:
    """与 agent 共用 connection.toml 里那把密钥；没配置时返回空串。"""
    connection = _connection()
    return connection.api_key if connection is not None else ""


def _connection():
    return load_connection(connection_path_for(default_state_path()))


def _completion_url(base: str, *, shared: bool) -> str:
    """共用连接配置时按 agent 的拼法；本地端点没有 /v1 时补上。"""
    text = base.strip().rstrip("/")
    if shared or text.endswith("/v1"):
        return text + "/chat/completions"
    return text + "/v1/chat/completions"


def default_timeout() -> float:
    raw = (os.environ.get(TIMEOUT_ENV) or "").strip()
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def complete_json(
    prompt: str, *, schema_hint: str, timeout: float | None = None
) -> dict | None:
    """向本地 OpenAI 兼容端点要一段 JSON。连不上或解析失败返回 None。

    地址、模型名与密钥优先取 connection.toml，和 agent 用同一份连接配置。
    不 import `provider.py`：那边是流式对话客户端，抽取要的是一次完整响应，
    共用会多出流式状态。也不重试：本地服务没起来时重试多少次都一样。
    """
    import httpx

    connection = _connection()
    if connection is not None:
        base, model, key = connection.base_url, connection.model, connection.api_key
    else:
        base = (os.environ.get(URL_ENV) or "").strip() or DEFAULT_URL
        model = (os.environ.get(MODEL_ENV) or "").strip() or DEFAULT_MODEL
        key = ""
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": "只输出 JSON，不要解释，不要 Markdown 代码块。字段：" + schema_hint,
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    if connection is not None and OPENCODE_HOST in connection.base_url.lower():
        # 这个网关的推理模型默认先想再答，30 秒内等不到完整 JSON
        payload["reasoning_effort"] = "none"
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    if connection is not None:
        # OpenCode 网关按会话路由，缺这个头会直接 400
        headers["x-opencode-session"] = f"ses_{uuid.uuid4().hex}"
    try:
        response = httpx.post(
            _completion_url(base, shared=connection is not None),
            json=payload,
            headers=headers,
            timeout=default_timeout() if timeout is None else timeout,
        )
    except httpx.HTTPError:
        return None
    if response.status_code >= 400:
        return None
    try:
        body = response.json()
        content = body["choices"][0]["message"]["content"]
        parsed = json.loads(content)
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None
