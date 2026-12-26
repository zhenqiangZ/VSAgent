from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, TextIO

from vsagent.core.event_bus import EventBus

# 日志子目录，与状态文件同在一个目录下
LOG_DIRECTORY = "logs"

# 私有思维字段不入日志：日志是用户与审计能读的项目记录，只留可见决定、
# 工具结果与版本。字段名按规范化下划线形式匹配，大小写与连字符都归一。
_PRIVATE_KEYS = frozenset({
    "reasoning",
    "reasoning_content",
    "reasoning_delta",
    "thinking",
    "thought",
    "thoughts",
    "private_thought",
    "private_thoughts",
    "chain_of_thought",
    "cot",
    "internal_monologue",
    "scratchpad",
    "hidden_reasoning",
    "analysis",
})
_SECRET_KEYS = frozenset({
    "api_key",
    "apikey",
    "authorization",
    "proxy_authorization",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "secret",
    "client_secret",
    "password",
    "passwd",
    "pwd",
    "credential",
    "credentials",
    "cookie",
    "set_cookie",
    "private_key",
    "session_key",
})
_SECRET_SUFFIXES = ("_api_key", "_secret", "_password", "_credential", "_token")
# 无关文件正文不抄进日志；需要追溯时记路径与版本即可。
_FILE_CONTENT_KEYS = frozenset({
    "file_content",
    "file_contents",
    "file_text",
    "file_data",
    "file_bytes",
    "file_blob",
    "raw_file",
    "raw_content",
    "raw_text",
    "attachment",
    "attachments",
    "attachment_content",
    "unrelated_content",
    "unrelated_file_content",
})
_PRIVATE_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.S,
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"password|passwd|secret|authorization)\b(\s*[:=]\s*)([^\s,;\"']+)"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]+")
_KEY_LIKE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")


def _normalized_key(key: Any) -> str:
    return str(key).strip().lower().replace("-", "_")


def _drop_key(key: Any) -> bool:
    name = _normalized_key(key)
    if name in _PRIVATE_KEYS or name in _SECRET_KEYS or name in _FILE_CONTENT_KEYS:
        return True
    if name.endswith(_SECRET_SUFFIXES):
        return True
    if name.endswith(("_file_content", "_raw_content", "_attachment_content")):
        return True
    return False


def _clean_text(value: str) -> str:
    cleaned = _PRIVATE_KEY_BLOCK.sub("[已隐去]", value)
    cleaned = _BEARER.sub("Bearer [已隐去]", cleaned)
    cleaned = _SECRET_ASSIGNMENT.sub(lambda m: f"{m.group(1)}{m.group(2)}[已隐去]", cleaned)
    return _KEY_LIKE.sub("[已隐去]", cleaned)


def sanitize(value: Any) -> Any:
    """递归清掉日志不该保留的字段与密钥，保留可见决定、工具结果与版本。"""
    if isinstance(value, dict):
        return {
            key: sanitize(item)
            for key, item in value.items()
            if not _drop_key(key)
        }
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        return _clean_text(value)
    return value


def log_directory_for(state_path: Path) -> Path:
    """按状态文件的位置给出日志目录。

    生产环境的状态文件在 `~/.vsagent/state.toml`，日志于是写到
    `~/.vsagent/logs/`；测试里状态文件在项目内，日志跟着它走，
    不会写进用户目录。
    """
    return state_path.parent / LOG_DIRECTORY


class TraceWriter:
    """把事件总线上的每一条事件追加成一行 JSON。

    订阅通配事件，循环层新加事件时这一处不用跟着改。
    日志按会话分开，写进**事件所属的根会话**那一份：子 agent 的步骤跟着
    根会话走，切换界面上的当前会话也不会把后来的行写进别人的文件。
    事件负载里只有 id，根会话编号要从外面问，所以这里持有一个换算函数。
    """

    def __init__(
        self,
        bus: EventBus,
        file_id: Callable[[str], str],
        directory: Path,
    ) -> None:
        self.bus = bus
        # 参数是事件里的会话编号（可能为空），返回日志文件名用的根会话编号。
        self.file_id = file_id
        self.directory = directory
        self._handle: TextIO | None = None
        self._handle_path: Path | None = None
        self._unsubscribe: Callable[[], None] | None = None
        # 写入缓冲。一次模型往返里有上百条 `part.update`（每个文本增量一条），
        # 每条都刷盘等于把一次对话写成几万次系统调用。留 200 毫秒的缓冲：
        # 进程真崩了，丢的也只是最后 200 毫秒，而崩溃前那一段仍然在文件里。
        self._buffer: list[str] = []
        self._buffer_chars = 0
        self._last_flush = time.monotonic()
        self.flush_interval = 0.2
        self.max_buffer = 64 * 1024
        # `part.update` 按部件采样：同一个部件每 250 毫秒最多一行。
        # 它的负载只有三个编号，正文在状态文件里，中间帧对回放没有信息。
        self.update_interval = 0.25
        self._last_update: dict[str, float] = {}

    def start(self) -> None:
        """建出日志目录并开始记录。"""
        self.directory.mkdir(parents=True, exist_ok=True)
        self._unsubscribe = self.bus.subscribe("*", self._write)

    def stop(self) -> None:
        """停止记录并关掉文件。"""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._close()

    def current_path(self) -> Path:
        """当前会话的日志文件路径。取路径的人通常马上要读，先刷一次缓冲。"""
        self._flush()
        return self.directory / f"{self.file_id('')}.jsonl"

    def _write(self, payload: dict[str, Any]) -> None:
        """把一条事件放进缓冲，按时间或大小刷出去。

        `part.update` 单独采样：同一个部件 250 毫秒内只留第一行。它不带正文，
        只说明「这一步还在动」；正文与工具结果都在状态文件里，少几帧不影响
        回放与成本分析，而一次 18 步的往返能因此从一万多行降到几百行。
        """
        event = str(payload.get("type", ""))
        if event == "part.update":
            key = str(payload.get("part_id", ""))
            now = time.monotonic()
            last = self._last_update.get(key, 0.0)
            if key and now - last < self.update_interval:
                return
            self._last_update[key] = now
        body = sanitize(
            {key: value for key, value in payload.items() if key != "type"}
        )
        line = json.dumps(
            {"at": time.time(), "event": event, "payload": body},
            ensure_ascii=False,
        )
        # 会话换了就先把旧缓冲写完再换句柄，避免把上一条会话的行写进新文件。
        path = self.directory / f"{self.file_id(str(payload.get('session_id') or ''))}.jsonl"
        if self._handle_path is not None and self._handle_path != path:
            self._flush()
        self._open(path)
        self._buffer.append(f"{line}\n")
        self._buffer_chars += len(line) + 1
        if (
            self._buffer_chars >= self.max_buffer
            or time.monotonic() - self._last_flush >= self.flush_interval
        ):
            self._flush()

    def _flush(self) -> None:
        """把缓冲里的行写进当前文件并刷盘。

        只写已有句柄，不在这里切换文件：切换由 `_open` 负责，切换前会先调
        本函数把旧会话的尾部写完。没有句柄时保留缓冲，等 `_open` 建好再写。
        """
        if not self._buffer or self._handle is None:
            return
        self._handle.write("".join(self._buffer))
        self._handle.flush()
        self._buffer.clear()
        self._buffer_chars = 0
        self._last_flush = time.monotonic()

    def _open(self, path: Path) -> TextIO:
        """取这个会话的文件句柄，路径变了就换一个。

        路径由调用方按事件自己的会话算出，这里不再问「当前是哪个会话」：
        用户切换界面时，已经发生的子 agent 事件仍要写进它自己的根会话。

        以 0600 创建：日志里有工具参数、权限判定原因与失败细节，和状态
        文件一样只该本用户读到。
        """
        if self._handle is None or self._handle_path != path:
            self._close()
            descriptor = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
            )
            self._handle = os.fdopen(descriptor, "a", encoding="utf-8")
            self._handle_path = path
        return self._handle

    def _close(self) -> None:
        """把缓冲写完再关掉当前的文件句柄。"""
        self._flush()
        if self._handle is not None:
            self._handle.close()
            self._handle = None
            self._handle_path = None


def recover_interrupted_turns(
    directory: Path,
    sessions,
    *,
    reason: str = "process_restart",
    label: str = "进程重启时仍在运行",
) -> int:
    """启动恢复：为被重启打断的轮次补写一条幂等的 turn.done。

    只在同一家族日志里没有该 message_id 的终态事件时追加；重复调用不会
    写第二遍。追加前先读现有文件，避免覆盖或重复。
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    by_family: dict[str, list[Any]] = {}
    for session in sessions or ():
        if str(getattr(session, "status", "") or "") != "interrupted":
            continue
        assistant = next(
            (message for message in reversed(getattr(session, "messages", ()) or ()) if message.role == "assistant"),
            None,
        )
        if assistant is None:
            continue
        # 已有明确终态的不补
        if str(getattr(assistant, "role", "")) != "assistant":
            continue
        family = str(getattr(session, "family_id", "") or getattr(session, "id", "") or "")
        by_family.setdefault(family, []).append((session, assistant))
    added = 0
    for family, items in by_family.items():
        path = directory / f"{family}.jsonl"
        seen: set[str] = set()
        if path.is_file():
            try:
                with path.open(encoding="utf-8") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if event.get("event") == "turn.done":
                            payload = event.get("payload") or {}
                            mid = str(payload.get("message_id") or "")
                            if mid:
                                seen.add(mid)
            except OSError:
                continue
        desc = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(desc, "a", encoding="utf-8") as handle:
            for session, message in items:
                mid = str(getattr(message, "id", "") or "")
                if not mid or mid in seen:
                    continue
                event = {
                    "at": time.time(),
                    "event": "turn.done",
                    "payload": {
                        "message_id": mid,
                        "session_id": str(getattr(session, "id", "") or ""),
                        "reason": reason,
                        "label": label,
                    },
                }
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
                seen.add(mid)
                added += 1
            handle.flush()
    return added
