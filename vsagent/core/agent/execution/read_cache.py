"""本轮历史回读的缓存：同一范围、同一版本只取一次。

回读的成本不只是工具调用本身：同一段原文在一次追问里被 `search_history`、
`recall_event`、`read_turn` 反复取回，每一次都会重新注入一大段正文。这里按
「调用方会话 + 目标会话 + 任务/尝试 + 有效权限 + 工具 + 规范化参数 + 内容版本」
做隔离，命中时先复核权限与版本：

- 内容仍在**实际发给模型的上下文**里：只给定位与必要摘要；
- 已被压缩或不在上下文里：从缓存恢复正文，不再读底层；
- 版本变了、权限撤了、内容失效：不返还旧缓存。

缓存只在内存里、只活一轮，不落盘，也不做第二套会话数据库。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping

DEFAULT_ENTRIES = 32
DEFAULT_CHARS = 160_000
# 单条缓存超过这个长度就不收：它本来就不该在上下文里反复出现，
# 收进来只会把容量挤满，下一次真正要重放时反而被淘汰。
MAX_ENTRY_CHARS = 60_000


def digest(value: Any) -> str:
    """稳定摘要。只哈希元数据，不为了算版本重读全文。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def event_version(event: Any) -> str:
    """一条事件的版本：切点、结论与流水元数据；不读原文正文。"""
    steps = [
        (
            step.seq,
            step.intent,
            step.result,
            tuple(step.tools),
            tuple(step.artifacts),
            tuple(step.issues),
            step.message_index,
            step.part_start,
            step.part_end,
        )
        for step in getattr(event, "steps", []) or []
    ]
    return digest(
        {
            "id": getattr(event, "id", ""),
            "cut": list(getattr(event, "cut", (0, 0))),
            "topic": getattr(event, "topic_index", 0),
            "title": getattr(event, "title", ""),
            "summary": getattr(event, "summary", ""),
            "handoff": getattr(event, "handoff", ""),
            "limits": getattr(event, "limits", ""),
            "issues": list(getattr(event, "open_issues", []) or []),
            "handles": list(getattr(event, "handles", []) or []),
            "paths": list(getattr(event, "paths", []) or []),
            "metrics": list(getattr(event, "metrics", []) or []),
            "failed": list(getattr(event, "failed_tools", []) or []),
            "steps": steps,
            "tokens": getattr(event, "tokens", 0),
        }
    )


def events_version(session: Any) -> str:
    """一份会话的事件层版本：用于主题清单、关键词检索与跨会话版本。"""
    return digest(
        {
            "session": getattr(session, "id", ""),
            "summary_upto": getattr(session, "summary_upto", 0),
            "events": [
                (getattr(event, "id", ""), event_version(event))
                for event in getattr(session, "events", []) or []
            ],
        }
    )


def step_version(session: Any, message_index: int, part_start: int, part_end: int) -> str:
    """一步的版本：消息身份 + 区间内 Part 身份；不读正文。"""
    messages = getattr(session, "messages", []) or []
    if message_index < 0 or message_index >= len(messages):
        return digest({"missing": [message_index, part_start, part_end]})
    message = messages[message_index]
    parts = message.parts[part_start:part_end]
    return digest(
        {
            "session": getattr(session, "id", ""),
            "message": message.id,
            "range": [part_start, part_end],
            "parts": [part.id for part in parts],
            "role": message.role,
        }
    )


def range_part_ids(session: Any, start: tuple[int, int], end: tuple[int, int]) -> frozenset[str]:
    """位置区间覆盖的 Part 身份。区间口径与事件切点、`read_turn` 一致。"""
    messages = getattr(session, "messages", []) or []
    first, last = start[0], end[0]
    if not messages or first >= len(messages):
        return frozenset()
    out: set[str] = set()
    for index in range(max(0, first), min(last, len(messages) - 1) + 1):
        message = messages[index]
        low = start[1] if index == first else 0
        high = end[1] if index == last else len(message.parts)
        for part in message.parts[low:high]:
            out.add(part.id)
    return frozenset(out)


def event_start(session: Any, event: Any) -> tuple[int, int]:
    """一条事件的起点：前一条的切点；首条从摘要覆盖处起。"""
    for index, item in enumerate(getattr(session, "events", []) or []):
        if item is event:
            if index == 0:
                return (int(getattr(session, "summary_upto", 0) or 0), 0)
            return tuple(getattr(session.events[index - 1], "cut", (0, 0)))
    return (0, 0)


def file_version(path: Path) -> str:
    """文件版本：设备、inode、大小、mtime、ctime。同路径替换换 inode，原位改写换时间。"""
    try:
        stat = path.stat()
    except OSError:
        return "missing"
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"


def request_key(
    *,
    caller_id: str,
    target_id: str,
    task_id: str = "",
    attempt: int = 0,
    auth: Any = (),
    tool: str,
    params: Mapping[str, Any],
) -> str:
    """按请求身份生成键。可见范围不同的两个调用绝不能共用一条。"""
    return digest(
        {
            "caller": caller_id,
            "target": target_id,
            "task": task_id,
            "attempt": int(attempt or 0),
            "auth": list(auth or ()),
            "tool": tool,
            "params": dict(params),
        }
    )


@dataclass
class CacheEntry:
    """一条可重放的读取结果。原文只存在内存里。"""

    version: str
    output: str
    where: str
    summary: str
    source_parts: frozenset[str] = frozenset()
    invocation: str = ""
    created: float = 0.0


@dataclass(frozen=True)
class CacheAnswer:
    """一次回读的结局。`denied` / `stale` 都不带正文。"""

    output: str = ""
    hit: bool = False
    replay: str = ""          # locator / full
    denied: bool = False
    stale: bool = False
    version: str = ""
    reason: str = ""


@dataclass
class _Flight:
    """同一键的并发读取：一个任务，多个等待者。"""

    task: asyncio.Task
    version: str
    waiters: int = 0


class ReadCache:
    """本轮的回读缓存。容量有上限，单飞（single-flight），不落盘。"""

    def __init__(self, *, limit: int = DEFAULT_ENTRIES, max_chars: int = DEFAULT_CHARS) -> None:
        self.limit = max(1, int(limit))
        self.max_chars = max(1, int(max_chars))
        self._entries: "OrderedDict[str, CacheEntry]" = OrderedDict()
        self._chars = 0
        self._inflight: dict[str, _Flight] = {}
        self._visible: frozenset[str] = frozenset()
        self._result_visible: dict[str, tuple[list[list[int]], str]] = {}
        # C3 结果存储：由循环层注入，ReadTool 按 result_id 读取片段时使用。
        self.result_store: Any = None
        self._recorder: Callable[[dict[str, Any]], None] | None = None
        self._stats: dict[str, int] = {
            "loads": 0,
            "hits": 0,
            "locators": 0,
            "replays": 0,
            "stores": 0,
            "evictions": 0,
            "invalidations": 0,
            "errors": 0,
            "stale": 0,
            "cancelled": 0,
        }

    def stats(self) -> dict[str, int]:
        return dict(self._stats)

    def set_visible(self, parts: Iterable[str]) -> None:
        """这一步真正发给模型的 Part。装配器每步更新一次。"""
        self._visible = frozenset(str(item) for item in parts or ())

    def set_result_visible(
        self, result_id: str, ranges: Iterable[Iterable[int]], version: str = ""
    ) -> None:
        """记录某个 result_id 当前在模型上下文中的可见区间。"""
        cleaned = [
            [int(item[0]), int(item[1])]
            for item in ranges or ()
            if isinstance(item, (list, tuple)) and len(item) >= 2
        ]
        self._result_visible[str(result_id)] = (cleaned, str(version or ""))

    def clear_result_visible(self, result_id: str | None = None) -> None:
        if result_id is None:
            self._result_visible.clear()
        else:
            self._result_visible.pop(str(result_id), None)

    def _ranges_visible(
        self, result_id: str, ranges: Iterable[Iterable[int]], version: str
    ) -> bool:
        entry = self._result_visible.get(str(result_id))
        if not entry:
            return False
        visible, visible_version = entry
        if visible_version and version and visible_version != version:
            return False
        merged: list[list[int]] = []
        for start, end in sorted((int(a), int(b)) for a, b in visible):
            if end <= start:
                continue
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        requested = [
            (int(item[0]), int(item[1]))
            for item in ranges or ()
            if isinstance(item, (list, tuple)) and len(item) >= 2
        ]
        if not requested:
            return False
        return all(
            any(start <= a and b <= end for start, end in merged)
            for a, b in requested
            if b > a
        )

    @staticmethod
    def _result_locator(result_id: str, ranges: Iterable[Iterable[int]]) -> str:
        text = "、".join(
            f"[{int(a)},{int(b)})" for a, b in ranges or () if int(b) > int(a)
        ) or "无"
        return (
            f"result_id={result_id} 的该范围仍在当前上下文中（可见范围 {text}），"
            "未重复展开。"
        )

    def set_recorder(self, recorder: Callable[[dict[str, Any]], None] | None) -> None:
        self._recorder = recorder

    def invalidate(self, key: str = "", reason: str = "manual") -> None:
        """撤掉一条或全部。用户要求刷新、授权收回、会话切换都走它。"""
        if key:
            self._drop(key, reason)
            return
        self._entries.clear()
        self._chars = 0
        self._stats["invalidations"] += 1

    def _note(
        self,
        outcome: str,
        *,
        where: str,
        version: str,
        replay: str = "",
        reason: str = "",
    ) -> None:
        if self._recorder is None:
            return
        self._recorder(
            {
                "scope": where,
                "version": version,
                "outcome": outcome,
                "replay": replay,
                "reason": reason,
            }
        )

    def _drop(self, key: str, reason: str) -> CacheEntry | None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._chars -= len(entry.output)
            self._stats["invalidations"] += 1
            self._note("invalidated", where=entry.where, version=entry.version, reason=reason)
        return entry

    def _locator(self, entry: CacheEntry) -> str:
        summary = entry.summary.strip()
        detail = f"（{summary}）" if summary else ""
        if entry.invocation:
            part_id = entry.invocation.rsplit("/", 1)[-1]
            if part_id and part_id in self._visible:
                return (
                    f"{entry.where} 的原文已在本轮工具结果中（当前上下文可见）{detail}，"
                    "未重复展开。"
                )
        if entry.source_parts and entry.source_parts <= self._visible:
            return f"{entry.where} 的原文仍在当前上下文中{detail}，未重复展开。"
        return ""

    async def fetch(
        self,
        key: str,
        *,
        version: str,
        loader: Callable[[], Awaitable[str]],
        valid: Callable[[], bool],
        version_now: Callable[[], str],
        where: str,
        summary: str,
        source_parts: Iterable[str] = (),
        invocation: str = "",
        refresh: bool = False,
    ) -> CacheAnswer:
        """命中/单飞/重放。权限或版本不成立时不返回旧正文。"""
        if refresh:
            self._drop(key, "refresh")
        entry = self._entries.get(key)
        if entry is not None:
            if entry.version != version:
                self._drop(key, "version")
            elif not valid():
                self._drop(key, "revoked")
                self._note("revoked", where=where, version=version, reason="permission")
                return CacheAnswer(denied=True, version=version, reason="permission")
            else:
                self._entries.move_to_end(key)
                self._stats["hits"] += 1
                locator = self._locator(entry)
                if locator:
                    self._stats["locators"] += 1
                    self._note("hit", where=where, version=version, replay="locator")
                    return CacheAnswer(locator, hit=True, replay="locator", version=version)
                self._stats["replays"] += 1
                self._note("hit", where=where, version=version, replay="full")
                return CacheAnswer(entry.output, hit=True, replay="full", version=version)

        flight = self._inflight.get(key)
        if flight is not None and flight.version == version:
            return await self._wait(
                flight, key=key, valid=valid, where=where, version=version
            )
        task = asyncio.create_task(
            self._load(
                key,
                version=version,
                loader=loader,
                valid=valid,
                version_now=version_now,
                where=where,
                summary=summary,
                source_parts=frozenset(str(item) for item in source_parts),
                invocation=invocation,
            )
        )
        flight = _Flight(task=task, version=version)
        self._inflight[key] = flight
        return await self._wait(flight, key=key, valid=valid, where=where, version=version)

    async def fetch_result(
        self,
        key: str,
        *,
        result_id: str,
        version: str,
        ranges: Iterable[Iterable[int]],
        loader: Callable[[], Awaitable[str]],
        valid: Callable[[], bool],
        version_now: Callable[[], str],
        where: str,
        summary: str = "",
        refresh: bool = False,
        denied_reason: str = "permission",
        reason_now: Callable[[], str] | None = None,
    ) -> CacheAnswer:
        """结果片段读取：先核验权限/版本，再按范围缓存。

        请求范围仍在当前模型上下文中时只返回定位，不重复展开；已折叠时从
        缓存或加载器恢复必要片段。
        """
        if refresh:
            self._drop(key, "refresh")
        if not valid():
            self._drop(key, "revoked")
            reason = reason_now() if callable(reason_now) else denied_reason
            self._note("revoked", where=where, version=version, reason=reason or denied_reason)
            return CacheAnswer(
                denied=True, version=version, reason=reason or denied_reason
            )
        if version_now() != version:
            self._drop(key, "version")
            self._note("stale", where=where, version=version, reason="version")
            return CacheAnswer(stale=True, version=version, reason="stale_version")
        if self._ranges_visible(result_id, ranges, version):
            self._stats["locators"] += 1
            self._note("hit", where=where, version=version, replay="locator")
            return CacheAnswer(
                self._result_locator(result_id, ranges),
                hit=True,
                replay="locator",
                version=version,
            )
        entry = self._entries.get(key)
        if entry is not None:
            if entry.version != version:
                self._drop(key, "version")
            elif not valid():
                self._drop(key, "revoked")
                reason = reason_now() if callable(reason_now) else denied_reason
                self._note("revoked", where=where, version=version, reason=reason or denied_reason)
                return CacheAnswer(
                    denied=True, version=version, reason=reason or denied_reason
                )
            else:
                self._entries.move_to_end(key)
                self._stats["hits"] += 1
                self._stats["replays"] += 1
                self._note("hit", where=where, version=version, replay="full")
                return CacheAnswer(entry.output, hit=True, replay="full", version=version)
        flight = self._inflight.get(key)
        if flight is not None and flight.version == version:
            return await self._wait(
                flight, key=key, valid=valid, where=where, version=version
            )
        task = asyncio.create_task(
            self._load(
                key,
                version=version,
                loader=loader,
                valid=valid,
                version_now=version_now,
                where=where,
                summary=summary,
                source_parts=frozenset(),
                invocation="",
            )
        )
        flight = _Flight(task=task, version=version)
        self._inflight[key] = flight
        return await self._wait(
            flight, key=key, valid=valid, where=where, version=version
        )

    async def _wait(
        self,
        flight: _Flight,
        *,
        key: str,
        valid: Callable[[], bool],
        where: str,
        version: str,
    ) -> CacheAnswer:
        flight.waiters += 1
        try:
            answer = await asyncio.shield(flight.task)
        finally:
            flight.waiters -= 1
            if flight.waiters <= 0 and not flight.task.done():
                flight.task.cancel()
                self._inflight.pop(key, None)
        if answer.denied or answer.stale:
            return answer
        # 每个等待者用自己的权限复核，不能借用第一个调用方的结论。
        if not valid():
            self._drop(key, "revoked")
            self._note("revoked", where=where, version=version, reason="permission")
            return CacheAnswer(denied=True, version=version, reason="permission")
        return answer

    async def _load(
        self,
        key: str,
        *,
        version: str,
        loader: Callable[[], Awaitable[str]],
        valid: Callable[[], bool],
        version_now: Callable[[], str],
        where: str,
        summary: str,
        source_parts: frozenset[str],
        invocation: str,
    ) -> CacheAnswer:
        try:
            output = await loader()
        except asyncio.CancelledError:
            self._stats["cancelled"] += 1
            self._note("cancelled", where=where, version=version, reason="waiter")
            self._inflight.pop(key, None)
            raise
        except Exception:
            self._stats["errors"] += 1
            self._note("error", where=where, version=version, reason="loader")
            self._inflight.pop(key, None)
            raise
        # 取回之后、写缓存之前复核：执行中撤权或版本变了都不收。
        if not valid():
            self._stats["invalidations"] += 1
            self._note("revoked", where=where, version=version, reason="permission")
            self._inflight.pop(key, None)
            return CacheAnswer(denied=True, version=version, reason="permission")
        if version_now() != version:
            self._stats["stale"] += 1
            self._note("stale", where=where, version=version, reason="version")
            self._inflight.pop(key, None)
            return CacheAnswer(stale=True, version=version, reason="stale_version")
        entry = CacheEntry(
            version=version,
            output=output,
            where=where,
            summary=summary,
            source_parts=source_parts,
            invocation=invocation,
            created=asyncio.get_running_loop().time(),
        )
        stored = self._store(key, entry)
        self._stats["loads"] += 1
        self._note("miss" if stored else "skipped", where=where, version=version)
        self._inflight.pop(key, None)
        return CacheAnswer(output, hit=False, version=version)

    def _store(self, key: str, entry: CacheEntry) -> bool:
        if len(entry.output) > MAX_ENTRY_CHARS or len(entry.output) > self.max_chars:
            return False
        while self._entries and (
            len(self._entries) >= self.limit
            or self._chars + len(entry.output) > self.max_chars
        ):
            _old_key, old = self._entries.popitem(last=False)
            self._chars -= len(old.output)
            self._stats["evictions"] += 1
        self._entries[key] = entry
        self._chars += len(entry.output)
        self._stats["stores"] += 1
        return True


def tool_scope(session: Any, tool_name: str) -> tuple[str, ...]:
    """有效读取权限：工具是否还在这张角色名单里。"""
    try:
        from vsagent.core.agent.roles.agents import allowed_tools

        names = tuple(allowed_tools(session) or ())
    except Exception:  # noqa: BLE001 - 装配异常不该让读历史变成崩溃
        names = ()
    return (tool_name, *names)


def tool_allowed(session: Any, tool_name: str) -> bool:
    return tool_name in tool_scope(session, tool_name)


class ResultReadService:
    """通用结果读取入口：按 result_id 与选择器取回，先核验再按范围缓存。"""

    def __init__(self, store: Any, cache: ReadCache | None = None, *, read_entry: str = "read") -> None:
        self.store = store
        self.cache = cache or ReadCache()
        self.read_entry = read_entry

    def note_visible(self, result_id: str, ranges: Iterable[Iterable[int]], version: str = "") -> None:
        self.cache.set_result_visible(result_id, ranges, version)

    def clear_visible(self, result_id: str | None = None) -> None:
        self.cache.clear_result_visible(result_id)

    async def read(
        self,
        result_id: str,
        selector: dict[str, Any],
        *,
        caller_session_id: str | None = None,
        caller_task_id: str | None = None,
        attempt: int | None = None,
        expected_version: str = "",
        authorized: bool = True,
        cancelled: bool = False,
        now: Any = None,
        budget: int = 4000,
        refresh: bool = False,
    ) -> dict[str, Any]:
        from vsagent.core.agent.execution.result_projection import SelectorError

        access = self.store.access(
            result_id,
            caller_session_id=caller_session_id,
            caller_task_id=caller_task_id,
            attempt=attempt,
            expected_version=expected_version,
            authorized=authorized,
            cancelled=cancelled,
            now=now,
        )
        if not access.get("allowed"):
            return {
                "status": "denied",
                "reason": access.get("reason", "denied"),
                "result_id": result_id,
                "content": "",
                "recoverable": False,
                "visible_ranges": [],
                "omitted_ranges": [],
                "complete": False,
            }
        try:
            ranges = self.store.selector_ranges(result_id, selector, budget=budget, now=now)
        except SelectorError as error:
            return {
                "status": "error",
                "reason": error.reason,
                "result_id": result_id,
                "content": "",
                "recoverable": False,
            }
        version = str(access.get("version") or "")
        key = request_key(
            caller_id=str(caller_session_id or ""),
            target_id=str(result_id),
            task_id=str(caller_task_id or ""),
            attempt=int(attempt or 0),
            auth=(self.read_entry, bool(authorized), bool(cancelled)),
            tool="read_result",
            params={
                "result_id": result_id,
                "selector": selector,
                "version": version,
                "budget": int(budget),
            },
        )

        async def loader() -> str:
            response = self.store.read(
                result_id,
                selector,
                caller_session_id=caller_session_id,
                caller_task_id=caller_task_id,
                attempt=attempt,
                expected_version=expected_version,
                authorized=authorized,
                cancelled=cancelled,
                now=now,
                budget=budget,
                read_entry=self.read_entry,
            )
            return json.dumps(response, ensure_ascii=False)

        def valid() -> bool:
            return bool(
                self.store.access(
                    result_id,
                    caller_session_id=caller_session_id,
                    caller_task_id=caller_task_id,
                    attempt=attempt,
                    expected_version=expected_version,
                    authorized=authorized,
                    cancelled=cancelled,
                    now=now,
                ).get("allowed")
            )

        def reason_now() -> str:
            return str(
                self.store.access(
                    result_id,
                    caller_session_id=caller_session_id,
                    caller_task_id=caller_task_id,
                    attempt=attempt,
                    expected_version=expected_version,
                    authorized=authorized,
                    cancelled=cancelled,
                    now=now,
                ).get("reason")
                or "permission"
            )

        answer = await self.cache.fetch_result(
            key,
            result_id=result_id,
            version=version,
            ranges=ranges,
            loader=loader,
            valid=valid,
            version_now=lambda: self.store.current_version(result_id),
            where=f"read_result result_id={result_id}",
            summary="",
            refresh=refresh,
            reason_now=reason_now,
        )
        if answer.denied or answer.stale:
            return {
                "status": "denied" if answer.denied else "error",
                "reason": answer.reason or ("revoked" if answer.denied else "stale_version"),
                "result_id": result_id,
                "content": "",
                "recoverable": False,
                "visible_ranges": [],
                "omitted_ranges": [],
                "complete": False,
            }
        if answer.replay == "locator":
            return {
                "status": "ok",
                "result_id": result_id,
                "content": answer.output,
                "locator": answer.output,
                "replay": "locator",
                "content_suppressed": True,
                "visible_ranges": [list(item) for item in ranges],
                "visible_chars": sum(int(b) - int(a) for a, b in ranges),
                "complete": False,
                "recoverable": bool(self.store.access(result_id, now=now).get("recoverable")),
            }
        try:
            response = json.loads(answer.output)
        except (TypeError, ValueError):
            response = {"status": "ok", "result_id": result_id, "content": answer.output}
        response["replay"] = "full"
        response["cache_hit"] = bool(answer.hit)
        return response

    async def read_full(
        self,
        result_id: str,
        *,
        page_chars: int = 2000,
        caller_session_id: str | None = None,
        caller_task_id: str | None = None,
        attempt: int | None = None,
        expected_version: str = "",
        authorized: bool = True,
        cancelled: bool = False,
        now: Any = None,
    ) -> dict[str, Any]:
        return self.store.read_full(
            result_id,
            page_chars=page_chars,
            caller_session_id=caller_session_id,
            caller_task_id=caller_task_id,
            attempt=attempt,
            expected_version=expected_version,
            authorized=authorized,
            cancelled=cancelled,
            now=now,
        )
