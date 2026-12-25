"""工具结果存储与结果引用（C3 v1.0.0）。

以 ``session_id``、``task_id``、``attempt``、``call_id`` 与内容版本绑定
``result_id``。正文优先复用会话 ``Part.tool_output``（受控会话存储）；本模块
只在受控状态目录写元数据索引（不含正文），重启后通过 ``bind_session`` 重新
核对 Part 内容摘要，内容缺失或变更时按真实可用性返回不可恢复原因。

结果引用只是恢复入口，不是正式交付物；完整正文不进入指标、日志或审计正文。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from vsagent.core.agent.execution.result_projection import (
    DEFAULT_READ_ENTRY,
    RESULT_FORMATS,
    Projection,
    ResultMeta,
    SelectorError,
    detect_format,
    project_text,
    select_text,
)

CONTRACT_FIELDS = (
    "result_id",
    "session_id",
    "task_id",
    "attempt",
    "call_id",
    "version",
    "status",
    "format",
    "source_complete",
    "stored",
    "total_chars",
    "visible_chars",
    "visible_ranges",
    "omitted_ranges",
    "recoverable",
    "expiry",
    "read_handle",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _result_id(
    session_id: str,
    task_id: str,
    attempt: int,
    call_id: str,
    version: str,
) -> str:
    raw = "\x1f".join(
        [session_id, task_id, str(int(attempt)), call_id, version]
    )
    return "result_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _source_complete_from_meta(
    tool_meta: dict[str, Any] | None, content: str, observed_chars: int | None
) -> tuple[bool, int | None]:
    meta = tool_meta if isinstance(tool_meta, dict) else {}
    observed = observed_chars
    raw_observed = meta.get("observed_chars")
    if observed is None and isinstance(raw_observed, int) and not isinstance(raw_observed, bool):
        observed = raw_observed
    if isinstance(meta.get("truncated"), bool) and meta["truncated"]:
        return False, observed
    if meta.get("original_locatable") is False:
        return False, observed
    reason = str(meta.get("truncation_reason") or "").strip()
    if reason and reason != "model_output_limit":
        return False, observed
    if isinstance(observed, int) and observed > len(content):
        return False, observed
    if isinstance(observed, int) and observed < len(content):
        observed = len(content)
    if observed is None:
        observed = len(content)
    return True, observed


@dataclass
class ResultRecord:
    result_id: str
    session_id: str
    task_id: str
    attempt: int
    call_id: str
    version: str
    status: str
    format: str
    source_complete: bool
    stored: bool
    total_chars: int
    visible_chars: int
    visible_ranges: list[list[int]]
    omitted_ranges: list[list[int]]
    recoverable: bool
    expiry: str
    read_handle: str
    content: str | None = None
    captured_stored: bool = True
    observed_chars: int | None = None
    part_id: str = ""
    message_id: str = ""
    content_sha256: str = ""
    revision: int = 1
    revoked: bool = False
    revoked_reason: str = ""
    created_at: float = 0.0
    unavailable_reason: str = ""
    read_entry: str = DEFAULT_READ_ENTRY
    read_interface_available: bool = True

    def expired(self, now: datetime | None = None) -> bool:
        expiry = _parse_time(self.expiry)
        if expiry is None:
            return False
        return (now or _utc_now()) >= expiry

    def recoverable_now(self, now: datetime | None = None) -> bool:
        return bool(
            self.stored
            and self.source_complete
            and not self.revoked
            and self.content is not None
            and not self.expired(now)
        )

    def meta(self, now: datetime | None = None) -> ResultMeta:
        reason = self.unavailable_reason
        if self.revoked and not reason:
            reason = self.revoked_reason or "revoked"
        if self.expired(now) and not reason:
            reason = "expired"
        if self.content is None and not reason:
            reason = "content_unavailable"
        if not self.source_complete and not reason:
            reason = "source_incomplete"
        return ResultMeta(
            result_id=self.result_id,
            version=self.version,
            source_complete=self.source_complete,
            recoverable=self.recoverable_now(now),
            expiry=self.expiry,
            read_entry=self.read_entry,
            read_interface_available=self.read_interface_available,
            unavailable_reason=reason,
            observed_chars=self.observed_chars,
            status=self.status,
        )

    def ref(self, now: datetime | None = None) -> dict[str, Any]:
        return {
            "result_id": self.result_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "attempt": int(self.attempt),
            "call_id": self.call_id,
            "version": self.version,
            "status": self.status,
            "format": self.format,
            "source_complete": bool(self.source_complete),
            "stored": bool(self.stored),
            "total_chars": int(self.total_chars),
            "visible_chars": int(self.visible_chars),
            "visible_ranges": [list(item) for item in self.visible_ranges],
            "omitted_ranges": [list(item) for item in self.omitted_ranges],
            "recoverable": self.recoverable_now(now),
            "expiry": self.expiry,
            "read_handle": self.read_handle,
        }


class ResultStore:
    """受控结果存储：元数据索引 + 会话 Part 正文绑定。"""

    def __init__(
        self,
        *,
        root: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        default_ttl_seconds: int | None = None,
        read_entry: str = DEFAULT_READ_ENTRY,
        read_interface_available: bool = True,
    ) -> None:
        self.root = Path(root) if root is not None else None
        self._clock = clock or _utc_now
        self.default_ttl_seconds = default_ttl_seconds
        self.read_entry = read_entry
        self.read_interface_available = read_interface_available
        self._records: dict[str, ResultRecord] = {}
        self._projections: dict[str, Projection] = {}
        self._revisions: dict[tuple[str, str, int, str], int] = {}
        self._latest: dict[tuple[str, str, int, str], str] = {}
        self._stats = {
            "recorded": 0, "denied": 0, "reads": 0,
            "revoked": 0, "persisted": 0, "loaded": 0, "bound": 0,
        }

    def now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def stats(self) -> dict[str, int]:
        return dict(self._stats)

    def _expiry_value(self, expiry: str | None) -> str:
        if expiry is None:
            if self.default_ttl_seconds is None:
                return ""
            expiry = _format_time(self.now() + timedelta(seconds=int(self.default_ttl_seconds)))
        text = str(expiry).strip()
        if not text:
            return ""
        parsed = _parse_time(text)
        if parsed is None:
            raise ValueError(f"invalid expiry: {expiry!r}")
        return _format_time(parsed)

    def record(
        self,
        *,
        session_id: str,
        task_id: str,
        attempt: int,
        call_id: str,
        content: str,
        status: str = "success",
        format: str | None = None,
        tool_name: str = "",
        tool_meta: dict[str, Any] | None = None,
        source_complete: bool | None = None,
        observed_chars: int | None = None,
        expiry: str | None = None,
        version: str | None = None,
        budget: int = 4000,
        part: Any = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        content = content if isinstance(content, str) else ""
        meta = tool_meta if isinstance(tool_meta, dict) else {}
        if source_complete is None:
            derived_complete, derived_observed = _source_complete_from_meta(
                meta, content, observed_chars
            )
        else:
            derived_complete = bool(source_complete)
            derived_observed = observed_chars
            if derived_observed is None:
                raw_observed = meta.get("observed_chars")
                if isinstance(raw_observed, int) and not isinstance(raw_observed, bool):
                    derived_observed = raw_observed
        if derived_observed is None:
            derived_observed = len(content)
        if derived_complete:
            derived_observed = max(len(content), int(derived_observed))
        derived_observed = max(len(content), int(derived_observed))

        call_key = (str(session_id), str(task_id), int(attempt), str(call_id))
        revision = self._revisions.get(call_key, 0) + 1
        self._revisions[call_key] = revision
        if not version:
            digest = _sha256(content)[:12]
            version = f"v{revision}:{digest}"
        result_id = _result_id(
            str(session_id), str(task_id), int(attempt), str(call_id), version
        )
        fmt = format if format in RESULT_FORMATS else detect_format(
            content, hint=str(meta.get("format") or ""), tool_name=tool_name
        )
        stored = bool(derived_complete and content is not None)
        expiry_text = self._expiry_value(expiry)
        read_handle = f"result://{session_id or '-'}/{result_id}?v={version}"
        record = ResultRecord(
            result_id=result_id,
            session_id=str(session_id),
            task_id=str(task_id),
            attempt=int(attempt),
            call_id=str(call_id),
            version=version,
            status="error" if status == "error" else "success",
            format=fmt,
            source_complete=derived_complete,
            stored=stored,
            total_chars=len(content),
            visible_chars=0,
            visible_ranges=[],
            omitted_ranges=[],
            recoverable=False,
            expiry=expiry_text,
            read_handle=read_handle,
            content=content,
            captured_stored=True,
            observed_chars=derived_observed,
            part_id=str(getattr(part, "id", "") or call_id),
            message_id=str(getattr(part, "message_id", "") or ""),
            content_sha256=_sha256(content),
            revision=revision,
            created_at=time.time(),
            read_entry=self.read_entry,
            read_interface_available=self.read_interface_available,
        )
        projection = project_text(
            content, format=fmt, budget=budget, meta=record.meta(self.now()), tool_name=tool_name
        )
        record.visible_ranges = projection.visible_ranges
        record.omitted_ranges = projection.omitted_ranges
        record.visible_chars = projection.visible_chars
        record.recoverable = record.recoverable_now(self.now())
        self._records[result_id] = record
        self._projections[result_id] = projection
        self._latest[call_key] = result_id
        self._stats["recorded"] += 1
        if self.root is not None and persist:
            self._save_metadata(record)
        return record.ref(self.now())

    def record_part(
        self,
        session: Any,
        part: Any,
        *,
        status: str | None = None,
        budget: int = 4000,
        persist: bool = True,
        expiry: str | None = None,
    ) -> dict[str, Any] | None:
        """把会话 Part 登记为结果引用，并把引用写回 ``part.tool_meta["result"]``。"""
        tool_status = getattr(part, "tool_status", None)
        value = getattr(tool_status, "value", tool_status)
        if status is None:
            if value == "failed":
                status = "error"
            elif value in ("completed", "success", None, ""):
                status = "success"
            else:
                return None
        content = getattr(part, "tool_output", "")
        if not isinstance(content, str):
            content = ""
        tool_meta = getattr(part, "tool_meta", None)
        if not isinstance(tool_meta, dict):
            tool_meta = {}
        ref = self.record(
            session_id=str(getattr(session, "id", "") or ""),
            task_id=str(getattr(session, "task_id", "") or ""),
            attempt=int(getattr(session, "task_attempt", 0) or 0),
            call_id=str(getattr(part, "id", "") or ""),
            content=content,
            status=status,
            tool_name=str(getattr(part, "tool_name", "") or ""),
            tool_meta=tool_meta,
            expiry=expiry,
            budget=budget,
            part=part,
            persist=persist,
        )
        updated = dict(tool_meta)
        updated["result"] = ref
        try:
            part.tool_meta = updated
        except Exception:
            pass
        return ref

    def record_for_part(self, part: Any) -> dict[str, Any] | None:
        meta = getattr(part, "tool_meta", None)
        if isinstance(meta, dict) and isinstance(meta.get("result"), dict):
            return meta["result"]
        return None

    def project(self, result_id: str) -> dict[str, Any]:
        record = self._records.get(result_id)
        if record is None:
            raise KeyError(result_id)
        ref = record.ref(self.now())
        record.recoverable = ref["recoverable"]
        return ref

    def projection(self, result_id: str) -> Projection | None:
        if result_id in self._projections:
            return self._projections[result_id]
        record = self._records.get(result_id)
        if record is None or record.content is None:
            return None
        projection = project_text(
            record.content,
            format=record.format,
            budget=4000,
            meta=record.meta(self.now()),
        )
        self._projections[result_id] = projection
        return projection

    def describe(self, result_id: str) -> dict[str, Any]:
        record = self._records.get(result_id)
        if record is None:
            raise KeyError(result_id)
        payload = record.ref(self.now())
        payload.update(
            {
                "observed_chars": record.observed_chars,
                "captured_stored": record.captured_stored,
                "content_available": record.content is not None,
                "part_id": record.part_id,
                "message_id": record.message_id,
                "content_sha256": record.content_sha256,
                "revision": record.revision,
                "revoked": record.revoked,
                "revoked_reason": record.revoked_reason,
                "unavailable_reason": record.unavailable_reason,
                "read_entry": record.read_entry,
            }
        )
        return payload

    def access(
        self,
        result_id: str,
        *,
        caller_session_id: str | None = None,
        caller_task_id: str | None = None,
        attempt: int | None = None,
        expected_version: str = "",
        authorized: bool = True,
        cancelled: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """只核验权限/身份/版本/过期/撤权，不返回正文。"""
        record = self._records.get(result_id)
        if record is None:
            return {"allowed": False, "reason": "not_found", "result_id": result_id}
        ok, reason = self._validate_access(
            record,
            caller_session_id=caller_session_id,
            caller_task_id=caller_task_id,
            attempt=attempt,
            expected_version=expected_version,
            authorized=authorized,
            cancelled=cancelled,
            now=now,
        )
        return {
            "allowed": ok,
            "reason": reason,
            "result_id": result_id,
            "version": record.version,
            "source_complete": record.source_complete,
            "total_chars": record.total_chars,
            "recoverable": record.recoverable_now(now or self.now()),
        }

    def current_version(self, result_id: str) -> str:
        record = self._records.get(result_id)
        return record.version if record is not None else "missing"

    def selector_ranges(
        self,
        result_id: str,
        selector: dict[str, Any],
        *,
        budget: int = 4000,
        now: datetime | None = None,
    ) -> list[list[int]]:
        record = self._records.get(result_id)
        if record is None or record.content is None:
            return []
        projection = select_text(
            record.content,
            format=record.format,
            selector=selector,
            budget=budget,
            meta=record.meta(now or self.now()),
        )
        return projection.visible_ranges

    def _denied(self, result_id: str, reason: str) -> dict[str, Any]:
        self._stats["denied"] += 1
        return {
            "status": "denied",
            "reason": reason,
            "result_id": result_id,
            "content": "",
            "visible_ranges": [],
            "omitted_ranges": [],
            "visible_chars": 0,
            "complete": False,
            "source_complete": False,
            "recoverable": False,
        }

    def _validate_access(
        self,
        record: ResultRecord,
        *,
        caller_session_id: str | None = None,
        caller_task_id: str | None = None,
        attempt: int | None = None,
        expected_version: str = "",
        authorized: bool = True,
        cancelled: bool = False,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        if record.revoked or not authorized:
            return False, record.revoked_reason or "revoked"
        if cancelled:
            return False, "cancelled"
        if caller_session_id is not None and str(caller_session_id) != record.session_id:
            return False, "cross_session"
        if caller_task_id is not None and str(caller_task_id) != record.task_id:
            return False, "cross_task"
        if attempt is not None and int(attempt) != int(record.attempt):
            return False, "attempt_mismatch"
        if record.expired(now or self.now()):
            return False, "expired"
        if expected_version and str(expected_version) != record.version:
            return False, "stale_version"
        call_key = (record.session_id, record.task_id, record.attempt, record.call_id)
        latest = self._latest.get(call_key)
        if latest and latest != record.result_id:
            return False, "stale_version"
        if record.content is None:
            return False, record.unavailable_reason or "content_unavailable"
        return True, ""

    def read(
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
        now: datetime | None = None,
        budget: int = 4000,
        read_entry: str | None = None,
    ) -> dict[str, Any]:
        record = self._records.get(result_id)
        if record is None:
            return self._denied(result_id, "not_found")
        ok, reason = self._validate_access(
            record,
            caller_session_id=caller_session_id,
            caller_task_id=caller_task_id,
            attempt=attempt,
            expected_version=expected_version,
            authorized=authorized,
            cancelled=cancelled,
            now=now,
        )
        if not ok:
            return self._denied(result_id, reason)
        if not isinstance(selector, dict):
            return {"status": "error", "reason": "selector_must_be_object", "result_id": result_id, "content": ""}
        meta = record.meta(now or self.now())
        if read_entry:
            meta = ResultMeta(
                result_id=meta.result_id,
                version=meta.version,
                source_complete=meta.source_complete,
                recoverable=meta.recoverable,
                expiry=meta.expiry,
                read_entry=read_entry,
                read_interface_available=meta.read_interface_available,
                unavailable_reason=meta.unavailable_reason,
                observed_chars=meta.observed_chars,
                status=meta.status,
            )
        try:
            projection = select_text(
                record.content or "",
                format=record.format,
                selector=selector,
                budget=budget,
                meta=meta,
            )
        except SelectorError as error:
            return {
                "status": "error",
                "reason": error.reason,
                "result_id": result_id,
                "content": "",
                "recoverable": False,
            }
        self._stats["reads"] += 1
        response: dict[str, Any] = {
            "status": "ok",
            "result_id": record.result_id,
            "session_id": record.session_id,
            "task_id": record.task_id,
            "attempt": record.attempt,
            "version": record.version,
            "format": record.format,
            "selector": selector,
            "content": projection.text,
            "visible_ranges": projection.visible_ranges,
            "omitted_ranges": projection.omitted_ranges,
            "visible_chars": projection.visible_chars,
            "total_chars": record.total_chars,
            "complete": bool(projection.complete and record.source_complete),
            "source_complete": record.source_complete,
            "recoverable": record.recoverable_now(now or self.now()),
            "closed": projection.closed,
            "notice": projection.notice,
            "next_offset": projection.next_offset,
            "next_line": projection.next_line,
            "next_record": projection.next_record,
            "extra": projection.extra,
            "observed_chars": record.observed_chars,
        }
        if not record.source_complete:
            response["unavailable_reason"] = "source_incomplete"
            response["lost_chars"] = max(
                0, int(record.observed_chars or 0) - int(record.total_chars)
            )
        return response

    def read_full(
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
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """按页完整遍历并校验缺页与重复；不重跑原程序。"""
        record = self._records.get(result_id)
        if record is None:
            return self._denied(result_id, "not_found")
        ok, reason = self._validate_access(
            record,
            caller_session_id=caller_session_id,
            caller_task_id=caller_task_id,
            attempt=attempt,
            expected_version=expected_version,
            authorized=authorized,
            cancelled=cancelled,
            now=now,
        )
        if not ok:
            return self._denied(result_id, reason)
        content = record.content or ""
        total = len(content)
        page_chars = max(1, int(page_chars))
        pages: list[dict[str, Any]] = []
        covered: list[list[int]] = []
        chunks: list[str] = []
        offset = 0
        while offset < total:
            end = min(total, offset + page_chars)
            page = self.read(
                result_id,
                {"kind": "chars", "start": offset, "end": end},
                caller_session_id=caller_session_id,
                caller_task_id=caller_task_id,
                attempt=attempt,
                expected_version=expected_version,
                authorized=authorized,
                cancelled=cancelled,
                now=now,
                budget=max(page_chars, end - offset),
            )
            if page.get("status") != "ok":
                return {
                    "status": page.get("status", "error"),
                    "reason": page.get("reason", "page_failed"),
                    "result_id": result_id,
                    "content": "",
                    "pages": pages,
                    "covered_ranges": covered,
                    "missing_ranges": [[offset, total]] if offset < total else [],
                    "duplicate_ranges": [],
                    "complete": False,
                    "source_complete": record.source_complete,
                    "recoverable": False,
                }
            piece = page.get("content") or ""
            chunks.append(piece)
            page_ranges = [list(item) for item in page.get("visible_ranges") or []]
            pages.append(
                {
                    "offset": offset,
                    "end": end,
                    "chars": len(piece),
                    "visible_ranges": page_ranges,
                }
            )
            covered.extend(page_ranges)
            offset = end
        # 校验覆盖：无缺口、无重复。
        covered_sorted = sorted(covered)
        missing: list[list[int]] = []
        duplicate: list[list[int]] = []
        cursor = 0
        for start, end in covered_sorted:
            if start > cursor:
                missing.append([cursor, start])
            elif start < cursor:
                duplicate.append([start, min(cursor, end)])
            cursor = max(cursor, end)
        if cursor < total:
            missing.append([cursor, total])
        content_ok = not missing and not duplicate
        full_content = "".join(chunks) if content_ok else ""
        return {
            "status": "ok" if content_ok else "error",
            "reason": "" if content_ok else "incomplete_traversal",
            "result_id": result_id,
            "session_id": record.session_id,
            "task_id": record.task_id,
            "attempt": record.attempt,
            "version": record.version,
            "format": record.format,
            "content": full_content,
            "pages": pages,
            "page_count": len(pages),
            "page_chars": page_chars,
            "covered_ranges": covered_sorted,
            "missing_ranges": missing,
            "duplicate_ranges": duplicate,
            "total_chars": record.total_chars,
            "complete": bool(content_ok and record.source_complete),
            "source_complete": record.source_complete,
            "recoverable": record.recoverable_now(now or self.now()),
            "observed_chars": record.observed_chars,
            **(
                {
                    "unavailable_reason": "source_incomplete",
                    "lost_chars": max(
                        0, int(record.observed_chars or 0) - int(record.total_chars)
                    ),
                }
                if not record.source_complete
                else {}
            ),
        }

    def validate_reference(
        self,
        ref: dict[str, Any],
        *,
        caller_session_id: str | None = None,
        caller_task_id: str | None = None,
        attempt: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """核验一份 C3 结果引用（可来自外部夹具或持久化记录）。"""
        if not isinstance(ref, dict):
            return {"allowed": False, "reason": "invalid_reference"}
        missing = [name for name in CONTRACT_FIELDS if name not in ref]
        if missing:
            return {
                "allowed": False,
                "reason": "invalid_reference:missing_fields:" + ",".join(missing),
            }
        result_id = str(ref.get("result_id") or "")
        expiry = _parse_time(str(ref.get("expiry") or ""))
        if expiry is not None and (now or self.now()) >= expiry:
            return {"allowed": False, "reason": "expired", "result_id": result_id}
        if caller_session_id is not None and str(caller_session_id) != str(ref.get("session_id") or ""):
            return {"allowed": False, "reason": "cross_session", "result_id": result_id}
        if caller_task_id is not None and str(caller_task_id) != str(ref.get("task_id") or ""):
            return {"allowed": False, "reason": "cross_task", "result_id": result_id}
        if attempt is not None and int(attempt) != int(ref.get("attempt") or 0):
            return {"allowed": False, "reason": "attempt_mismatch", "result_id": result_id}
        if not bool(ref.get("source_complete")):
            return {"allowed": False, "reason": "source_incomplete", "result_id": result_id}
        if not bool(ref.get("stored")):
            return {"allowed": False, "reason": "not_stored", "result_id": result_id}
        if not bool(ref.get("recoverable")):
            return {"allowed": False, "reason": "unrecoverable", "result_id": result_id}
        return {"allowed": True, "reason": "", "result_id": result_id}

    def revoke(self, result_id: str, reason: str = "revoked") -> bool:
        record = self._records.get(result_id)
        if record is None:
            return False
        record.revoked = True
        record.revoked_reason = reason or "revoked"
        record.recoverable = False
        self._stats["revoked"] += 1
        if self.root is not None:
            self._save_metadata(record)
        return True

    def revoke_scope(
        self,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        reason: str = "revoked",
    ) -> int:
        count = 0
        for record in self._records.values():
            if session_id is not None and record.session_id != session_id:
                continue
            if task_id is not None and record.task_id != task_id:
                continue
            if self.revoke(record.result_id, reason):
                count += 1
        return count

    def _metadata_path(self, record: ResultRecord) -> Path:
        assert self.root is not None
        folder = self.root / "results" / (record.session_id or "_")
        return folder / f"{record.result_id}.json"

    def _save_metadata(self, record: ResultRecord) -> None:
        if self.root is None:
            return
        path = self._metadata_path(record)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = record.ref(self.now())
        payload.update(
            {
                "observed_chars": record.observed_chars,
                "captured_stored": record.captured_stored,
                "part_id": record.part_id,
                "message_id": record.message_id,
                "content_sha256": record.content_sha256,
                "revision": record.revision,
                "revoked": record.revoked,
                "revoked_reason": record.revoked_reason,
                "created_at": record.created_at,
                "unavailable_reason": record.unavailable_reason,
                "read_entry": record.read_entry,
                "read_interface_available": record.read_interface_available,
            }
        )
        temp = path.with_name(f".{path.name}.tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(temp, path)
        self._stats["persisted"] += 1

    def load_metadata(self) -> int:
        if self.root is None:
            return 0
        folder = self.root / "results"
        if not folder.is_dir():
            return 0
        loaded = 0
        for path in sorted(folder.glob("*/*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            missing = [name for name in CONTRACT_FIELDS if name not in data]
            if missing:
                continue
            result_id = str(data["result_id"])
            if result_id in self._records and self._records[result_id].content is not None:
                continue
            record = ResultRecord(
                result_id=result_id,
                session_id=str(data.get("session_id") or ""),
                task_id=str(data.get("task_id") or ""),
                attempt=int(data.get("attempt") or 0),
                call_id=str(data.get("call_id") or ""),
                version=str(data.get("version") or ""),
                status=str(data.get("status") or "success"),
                format=str(data.get("format") or "text"),
                source_complete=bool(data.get("source_complete")),
                stored=bool(data.get("stored")),
                total_chars=int(data.get("total_chars") or 0),
                visible_chars=int(data.get("visible_chars") or 0),
                visible_ranges=[list(item) for item in data.get("visible_ranges") or []],
                omitted_ranges=[list(item) for item in data.get("omitted_ranges") or []],
                recoverable=False,
                expiry=str(data.get("expiry") or ""),
                read_handle=str(data.get("read_handle") or ""),
                content=None,
                captured_stored=bool(data.get("captured_stored")),
                observed_chars=data.get("observed_chars"),
                part_id=str(data.get("part_id") or ""),
                message_id=str(data.get("message_id") or ""),
                content_sha256=str(data.get("content_sha256") or ""),
                revision=int(data.get("revision") or 1),
                revoked=bool(data.get("revoked")),
                revoked_reason=str(data.get("revoked_reason") or ""),
                created_at=float(data.get("created_at") or 0.0),
                unavailable_reason=str(data.get("unavailable_reason") or ""),
                read_entry=str(data.get("read_entry") or self.read_entry),
                read_interface_available=bool(
                    data.get("read_interface_available", self.read_interface_available)
                ),
            )
            self._records[result_id] = record
            call_key = (record.session_id, record.task_id, record.attempt, record.call_id)
            self._revisions[call_key] = max(
                self._revisions.get(call_key, 0), record.revision
            )
            latest = self._latest.get(call_key)
            if latest is None or record.revision >= self._records[latest].revision:
                self._latest[call_key] = result_id
            loaded += 1
        self._stats["loaded"] += loaded
        return loaded

    def attach_content(self, result_id: str, content: str) -> bool:
        record = self._records.get(result_id)
        if record is None or not isinstance(content, str):
            return False
        if record.content_sha256 and _sha256(content) != record.content_sha256:
            record.unavailable_reason = "stale_version"
            record.stored = False
            record.recoverable = False
            return False
        record.content = content
        record.captured_stored = True
        record.total_chars = len(content)
        if record.source_complete:
            record.stored = True
        record.recoverable = record.recoverable_now(self.now())
        self._stats["bound"] += 1
        return True

    def bind_session(self, session: Any) -> int:
        """重启后从会话 Part 重新绑定正文，并核对内容摘要。"""
        session_id = str(getattr(session, "id", "") or "")
        parts: dict[str, Any] = {}
        for message in getattr(session, "messages", []) or []:
            for part in getattr(message, "parts", []) or []:
                part_id = str(getattr(part, "id", "") or "")
                if part_id:
                    parts[part_id] = part
        bound = 0
        for record in self._records.values():
            if record.session_id != session_id or record.content is not None:
                continue
            part = parts.get(record.part_id) or parts.get(record.call_id)
            if part is None:
                record.unavailable_reason = "content_unavailable"
                continue
            content = getattr(part, "tool_output", "")
            if not isinstance(content, str):
                record.unavailable_reason = "content_unavailable"
                continue
            if self.attach_content(record.result_id, content):
                bound += 1
        return bound

    def snapshot(self) -> list[dict[str, Any]]:
        return [self.describe(result_id) for result_id in sorted(self._records)]


def is_deliverable_result_ref(ref: Any) -> bool:
    """结果引用只是恢复入口，不自动成为正式交付物。"""
    return False


__all__ = [
    "CONTRACT_FIELDS",
    "ResultRecord",
    "ResultStore",
    "is_deliverable_result_ref",
]
