"""Low-sensitivity runtime audit records for one session turn.

Metrics answer a narrower question than logs: what was requested, what was
actually executed or injected, and why.  They never store message text, tool
output, prompts, file contents or credentials.  A missing observation is
``unknown``/``not_available``; it is never converted into a zero count.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence


STANDARD_LAYERS = (
    "prefix",
    "profile_memory",
    "project_memory",
    "task",
    "event",
    "recent",
    "evidence",
    "history",
)


def hash_prefix(prefix: str) -> str:
    """脱敏前缀版本：只记 SHA-256 前缀，不落提示词正文。"""
    return "sha256:" + hashlib.sha256(str(prefix or "").encode("utf-8")).hexdigest()[:16]


prefix_version = hash_prefix


def segment_hashes(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """最终序列化消息的脱敏段哈希（索引、角色、内容哈希前缀）。"""
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(messages):
        blob = json.dumps(dict(item), ensure_ascii=False, sort_keys=True, default=str)
        rows.append(
            {
                "i": index,
                "role": str(item.get("role") or ""),
                "h": hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12],
            }
        )
    return rows


def first_dynamic_change(
    previous: Sequence[Mapping[str, Any]] | None,
    current: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """两条请求的脱敏段列表第一处变化位置（不是供应商缓存读数）。"""
    if previous is None:
        return {"index": 0, "role": "initial", "kind": "initial_request"}
    limit = min(len(previous), len(current))
    for index in range(limit):
        before = previous[index]
        after = current[index]
        if str(before.get("h") or "") != str(after.get("h") or ""):
            role = str(after.get("role") or "")
            if index == 0:
                kind = "prefix_system"
            elif role == "user":
                kind = "dynamic_header_or_block"
            else:
                kind = "dynamic_recent_or_evidence"
            return {
                "index": index,
                "role": role,
                "kind": kind,
                "previous_hash": str(before.get("h") or ""),
                "current_hash": str(after.get("h") or ""),
            }
    if len(previous) != len(current):
        index = limit
        after = current[index] if index < len(current) else {}
        return {
            "index": index,
            "role": str(after.get("role") or ""),
            "kind": "message_count_changed",
            "previous_hash": "",
            "current_hash": str(after.get("h") or ""),
        }
    return {"index": -1, "role": "", "kind": "unchanged"}


@dataclass
class RequestRecord:
    """单次模型请求的分层估算与供应商读数（两者严格分开）。"""

    request_id: str
    session_id: str = ""
    task_id: str = ""
    turn_id: str = ""
    role: str = ""
    attempt: int = 0
    step: int = 0
    model: str = ""
    parameters: str = ""
    prefix_version: str = ""
    layers: dict[str, int] = field(default_factory=dict)
    estimated_total: int = 0
    segments: list[dict[str, Any]] = field(default_factory=list)
    dynamic_change: dict[str, Any] = field(default_factory=dict)
    provider_input: int | None = None
    provider_cached: int | None = None
    provider_output: int | None = None
    provider_uncached: int | None = None
    provider_source: str = "unknown"
    provider_unknown: bool = True
    folded: int = 0
    folded_source_ids: list[str] = field(default_factory=list)
    removed: int = 0
    conflicts: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    duplicates: int = 0
    source: str = ""

    def as_dict(self, *, include_segments: bool = False) -> dict[str, Any]:
        row = {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "turn_id": self.turn_id,
            "role": self.role,
            "attempt": self.attempt,
            "step": self.step,
            "model": self.model,
            "parameters": self.parameters,
            "prefix_version": self.prefix_version,
            "layers": {key: int(value) for key, value in self.layers.items()},
            "estimated_total": int(self.estimated_total),
            "dynamic_change": dict(self.dynamic_change),
            "provider_usage": {
                "input": self.provider_input,
                "cached": self.provider_cached,
                "output": self.provider_output,
                "uncached": self.provider_uncached,
            },
            "provider_source": self.provider_source,
            "unknown": bool(self.provider_unknown),
            "lifecycle": {
                "folded": self.folded,
                "folded_source_ids": list(self.folded_source_ids),
                "removed": self.removed,
                "conflicts": self.conflicts,
                "status_counts": dict(self.status_counts),
            },
            "duplicates": self.duplicates,
            "source": self.source,
        }
        if include_segments:
            row["segments"] = [dict(item) for item in self.segments]
        return row


@dataclass(frozen=True)
class MetricEvent:
    kind: str
    session_id: str = ""
    task_id: str = ""
    turn_id: str = ""
    role: str = ""
    # ``request_id`` identifies one model request; ``call_id`` identifies the
    # tool call whose output was measured. They are separate because one
    # request can contain many tool results and one tool result can be reused
    # in many requests.
    request_id: str = ""
    call_id: str = ""
    attempt: int = 0
    source: str = ""
    scope: str = ""
    status: str = ""
    reason: str = ""
    amount: int = 0
    unknown: bool = False
    reused: bool = False
    clipped: bool = False
    # 关联键：调用标识、part、任务尝试与请求；重放份额单独记。
    invocation_id: str = ""
    part_id: str = ""
    task_attempt: int = 0
    # 截断前可观测量、交给模型前的文本估算、截断原因与原文是否仍可定位。
    observed_chars: int | None = None
    model_tokens: int | None = None
    truncation_reason: str = ""
    locatable: bool | None = None
    replay: str = ""
    # C4 上下文生命周期与请求级定位（只记标识/状态，不记正文）。
    source_id: str = ""
    item_version: str = ""
    context_status: str = ""
    superseded_by: str = ""
    prefix_version: str = ""
    model: str = ""
    layer: str = ""
    dynamic_index: int = -1

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "turn_id": self.turn_id,
            "role": self.role,
            "request_id": self.request_id,
            "call_id": self.call_id,
            "attempt": self.attempt,
            "source": self.source,
            "scope": self.scope,
            "status": self.status,
            "reason": self.reason,
            "amount": self.amount,
            "unknown": self.unknown,
            "reused": self.reused,
            "clipped": self.clipped,
            "invocation_id": self.invocation_id,
            "part_id": self.part_id,
            "task_attempt": self.task_attempt,
            "observed_chars": self.observed_chars,
            "model_tokens": self.model_tokens,
            "truncation_reason": self.truncation_reason,
            "locatable": self.locatable,
            "replay": self.replay,
            "source_id": self.source_id,
            "item_version": self.item_version,
            "context_status": self.context_status,
            "superseded_by": self.superseded_by,
            "prefix_version": self.prefix_version,
            "model": self.model,
            "layer": self.layer,
            "dynamic_index": self.dynamic_index,
        }


@dataclass
class RuntimeMetrics:
    """Per-turn audit ledger; in memory only and safe to log without正文."""

    session_id: str = ""
    task_id: str = ""
    turn_id: str = ""
    role: str = ""
    invocation_id: str = ""
    task_attempt: int = 0
    events: list[MetricEvent] = field(default_factory=list)
    requests: list[RequestRecord] = field(default_factory=list)
    duplicate_requests: list[dict[str, Any]] = field(default_factory=list)
    _seen: set[tuple[str, str, str, int]] = field(default_factory=set, init=False)
    _request_index: dict[str, RequestRecord] = field(default_factory=dict, init=False)

    def record(
        self,
        kind: str,
        *,
        request_id: str = "",
        call_id: str = "",
        attempt: int = 0,
        source: str = "",
        scope: str = "",
        status: str = "",
        reason: str = "",
        amount: int = 0,
        unknown: bool = False,
        reused: bool = False,
        clipped: bool = False,
        dedupe: bool = True,
        invocation_id: str = "",
        part_id: str = "",
        task_attempt: int = 0,
        observed_chars: int | None = None,
        model_tokens: int | None = None,
        truncation_reason: str = "",
        locatable: bool | None = None,
        replay: str = "",
        source_id: str = "",
        item_version: str = "",
        context_status: str = "",
        superseded_by: str = "",
        prefix_version: str = "",
        model: str = "",
        layer: str = "",
        dynamic_index: int = -1,
    ) -> bool:
        """Append one observation; exact duplicate request/call pairs are ignored."""
        key = (kind, request_id, call_id, int(attempt))
        if dedupe and (request_id or call_id) and key in self._seen:
            return False
        if request_id or call_id:
            self._seen.add(key)
        self.events.append(
            MetricEvent(
                kind=kind,
                session_id=self.session_id,
                task_id=self.task_id,
                turn_id=self.turn_id,
                role=self.role,
                request_id=request_id,
                call_id=call_id,
                attempt=int(attempt),
                source=source,
                scope=scope,
                status=status,
                reason=reason,
                amount=max(0, int(amount)),
                unknown=bool(unknown),
                reused=bool(reused),
                clipped=bool(clipped),
                invocation_id=str(invocation_id or self.invocation_id),
                part_id=str(part_id or call_id),
                task_attempt=int(task_attempt or self.task_attempt),
                observed_chars=observed_chars,
                model_tokens=model_tokens,
                truncation_reason=str(truncation_reason or ""),
                locatable=locatable,
                replay=str(replay or ""),
                source_id=str(source_id or ""),
                item_version=str(item_version or ""),
                context_status=str(context_status or ""),
                superseded_by=str(superseded_by or ""),
                prefix_version=str(prefix_version or ""),
                model=str(model or ""),
                layer=str(layer or ""),
                dynamic_index=int(dynamic_index),
            )
        )
        return True

    def record_request(
        self,
        request_id: str,
        *,
        layers: Mapping[str, Any] | None = None,
        prefix_version: str = "",
        model: str = "",
        parameters: str = "",
        dynamic_change: Mapping[str, Any] | None = None,
        segments: Sequence[Mapping[str, Any]] | None = None,
        provider_usage: Mapping[str, Any] | None = None,
        provider_source: str = "",
        step: int = 0,
        attempt: int = 0,
        source: str = "",
        lifecycle: Mapping[str, Any] | None = None,
        session_id: str = "",
        task_id: str = "",
        turn_id: str = "",
        role: str = "",
    ) -> dict[str, Any]:
        """记录一次请求的分层估算与供应商读数；重复 request_id 只留痕不重计。"""
        key = str(request_id or "").strip()
        if not key:
            raise ValueError("request_id 必填：重复计量必须可由请求 ID 追溯")
        existing = self._request_index.get(key)
        if existing is not None:
            existing.duplicates += 1
            self.duplicate_requests.append(
                {
                    "request_id": key,
                    "duplicate_index": existing.duplicates,
                    "source": str(source or ""),
                    "kind": "duplicate_request_record",
                }
            )
            return existing.as_dict()
        normalized: dict[str, int] = {}
        for layer in STANDARD_LAYERS:
            raw = (layers or {}).get(layer, 0)
            try:
                value = int(raw or 0)
            except (TypeError, ValueError):
                value = 0
            normalized[layer] = max(0, value)
        for layer, raw in (layers or {}).items():
            if layer in normalized:
                continue
            try:
                normalized[str(layer)] = max(0, int(raw or 0))
            except (TypeError, ValueError):
                normalized[str(layer)] = 0
        total = sum(normalized.values())

        provider_input = provider_cached = provider_output = provider_uncached = None
        unknown = True
        source_name = str(provider_source or "unknown")
        if isinstance(provider_usage, Mapping) and not provider_usage.get("unknown"):
            if str(provider_usage.get("status") or "") not in ("unknown", "not_available"):
                def _number(name: str) -> int | None:
                    value = provider_usage.get(name)
                    if value is None or isinstance(value, bool):
                        return None
                    try:
                        return max(0, int(value))
                    except (TypeError, ValueError):
                        return None

                provider_input = _number("input")
                provider_cached = _number("cached")
                provider_output = _number("output")
                provider_uncached = _number("uncached")
                if (
                    provider_uncached is None
                    and provider_input is not None
                    and provider_cached is not None
                ):
                    provider_uncached = max(0, provider_input - provider_cached)
                if provider_input is not None or provider_output is not None:
                    source_name = str(provider_source or "provider")
                unknown = any(
                    value is None
                    for value in (provider_input, provider_cached, provider_output)
                )
        seg_rows = [dict(item) for item in (segments or [])]
        if dynamic_change is not None:
            change = dict(dynamic_change)
        else:
            previous = self.requests[-1].segments if self.requests else None
            change = first_dynamic_change(previous, seg_rows)
        lifecycle_data = dict(lifecycle or {})
        record = RequestRecord(
            request_id=key,
            session_id=str(session_id or self.session_id),
            task_id=str(task_id or self.task_id),
            turn_id=str(turn_id or self.turn_id),
            role=str(role or self.role),
            attempt=int(attempt or 0),
            step=int(step or 0),
            model=str(model or ""),
            parameters=str(parameters or ""),
            prefix_version=str(prefix_version or ""),
            layers=normalized,
            estimated_total=total,
            segments=seg_rows,
            dynamic_change=change,
            provider_input=provider_input,
            provider_cached=provider_cached,
            provider_output=provider_output,
            provider_uncached=provider_uncached,
            provider_source=source_name,
            provider_unknown=bool(unknown),
            folded=int(lifecycle_data.get("folded", 0) or 0),
            folded_source_ids=[
                str(item) for item in lifecycle_data.get("folded_source_ids", []) or []
            ],
            removed=int(lifecycle_data.get("removed", 0) or 0),
            conflicts=int(lifecycle_data.get("conflicts", 0) or 0),
            status_counts={
                str(name): int(count)
                for name, count in (lifecycle_data.get("status_counts") or {}).items()
            },
            source=str(source or ""),
        )
        self.requests.append(record)
        self._request_index[key] = record
        return record.as_dict()

    def record_from_bundle(
        self,
        request_id: str,
        *,
        bundle_metrics: Mapping[str, Any],
        model: str = "",
        parameters: str = "",
        provider_usage: Mapping[str, Any] | None = None,
        provider_source: str = "",
        step: int = 0,
        attempt: int = 0,
        source: str = "context_bundle",
    ) -> dict[str, Any]:
        """适配 ContextBundle.metrics：分层估算取自装配结果，供应商读数单独传入。"""
        layers = bundle_metrics.get("usage") or bundle_metrics.get("layers") or {}
        segments = bundle_metrics.get("segments") or []
        dynamic_change = bundle_metrics.get("dynamic_change")
        if dynamic_change is None and segments:
            previous = self.requests[-1].segments if self.requests else None
            dynamic_change = first_dynamic_change(previous, segments)
        return self.record_request(
            request_id,
            layers=layers,
            prefix_version=str(bundle_metrics.get("prefix_version") or ""),
            model=model,
            parameters=parameters,
            dynamic_change=dynamic_change,
            segments=segments,
            provider_usage=provider_usage,
            provider_source=provider_source,
            step=step,
            attempt=attempt,
            source=source,
            lifecycle=bundle_metrics.get("lifecycle") or {},
        )

    def request(self, request_id: str) -> dict[str, Any] | None:
        record = self._request_index.get(str(request_id or ""))
        return record.as_dict() if record is not None else None

    def request_ledger(self, *, include_segments: bool = False) -> list[dict[str, Any]]:
        return [
            record.as_dict(include_segments=include_segments)
            for record in self.requests
        ]

    def provider_totals(self) -> dict[str, Any]:
        """只汇总已观测到的供应商读数；未知项保持 None 与计数，不写成零。"""
        totals: dict[str, Any] = {
            "requests": len(self.requests),
            "unknown_requests": sum(1 for row in self.requests if row.provider_unknown),
            "duplicate_records": len(self.duplicate_requests),
            "input": None,
            "cached": None,
            "output": None,
            "uncached": None,
        }
        for field_name in ("input", "cached", "output", "uncached"):
            values = [
                getattr(row, f"provider_{field_name}")
                for row in self.requests
                if getattr(row, f"provider_{field_name}") is not None
            ]
            totals[field_name] = sum(values) if values else None
        return totals

    def record_lifecycle(
        self,
        item: Mapping[str, Any],
        action: str,
        *,
        request_id: str = "",
        reason: str = "",
    ) -> bool:
        """记录一次 C4 状态/折叠/恢复元数据事件（不含正文）。"""
        return self.record(
            "context_lifecycle",
            request_id=request_id,
            source_id=str(item.get("source_id") or ""),
            item_version=str(item.get("version") or ""),
            context_status=str(item.get("status") or ""),
            superseded_by=str(item.get("superseded_by") or ""),
            status=action,
            reason=str(reason or item.get("reason") or ""),
        )

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for event in self.events:
            out[event.kind] = out.get(event.kind, 0) + 1
        return out

    def snapshot(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "task_id": self.task_id,
            "turn_id": self.turn_id,
            "role": self.role,
            "invocation_id": self.invocation_id,
            "task_attempt": self.task_attempt,
            "counts": self.counts(),
            "events": [event.as_dict() for event in self.events],
            "requests": self.request_ledger(),
            "duplicate_requests": [dict(row) for row in self.duplicate_requests],
            "provider_totals": self.provider_totals(),
        }

    def output_accounting(self) -> dict[str, Any]:
        """对账唯一输出与累计注入：每个 call 只记一次原始量，注入按 request 累加。"""
        calls: dict[str, dict[str, Any]] = {}
        totals = {
            "raw_events": 0,
            "raw_amount": 0,
            "injected_events": 0,
            "injected_amount": 0,
            "unknown_events": 0,
            "archived_events": 0,
        }
        for event in self.events:
            if event.kind == "tool_output_raw":
                key = event.part_id or event.call_id
                row = calls.setdefault(
                    key,
                    {
                        "raw_events": 0,
                        "raw_amount": 0,
                        "injected_events": 0,
                        "injected_amount": 0,
                        "requests": [],
                        "unknown": False,
                        "observed_chars": event.observed_chars,
                        "truncation_reason": event.truncation_reason,
                        "locatable": event.locatable,
                    },
                )
                row["raw_events"] += 1
                row["raw_amount"] += event.amount
                if event.unknown:
                    row["unknown"] = True
                    totals["unknown_events"] += 1
                totals["raw_events"] += 1
                totals["raw_amount"] += event.amount
            elif event.kind == "tool_output_injected":
                key = event.part_id or event.call_id
                row = calls.setdefault(
                    key,
                    {
                        "raw_events": 0,
                        "raw_amount": 0,
                        "injected_events": 0,
                        "injected_amount": 0,
                        "requests": [],
                        "unknown": False,
                        "observed_chars": event.observed_chars,
                        "truncation_reason": event.truncation_reason,
                        "locatable": event.locatable,
                    },
                )
                row["injected_events"] += 1
                row["injected_amount"] += event.amount
                if event.request_id and event.request_id not in row["requests"]:
                    row["requests"].append(event.request_id)
                if event.unknown:
                    row["unknown"] = True
                    totals["unknown_events"] += 1
                if event.status == "archived":
                    totals["archived_events"] += 1
                totals["injected_events"] += 1
                totals["injected_amount"] += event.amount
        return {"totals": totals, "calls": calls}

    def render(self) -> str:
        """Compact, non-sensitive summary for a receipt or test."""
        pieces = [f"{kind}={count}" for kind, count in sorted(self.counts().items())]
        return " ".join(pieces) or "no observations"


def compare_request_ledgers(
    before: Sequence[Mapping[str, Any]] | "RuntimeMetrics",
    after: Sequence[Mapping[str, Any]] | "RuntimeMetrics",
) -> list[dict[str, Any]]:
    """同轨迹前后请求差异表：按请求序号对齐，保留供应商未知读数。"""
    before_rows = (
        before.request_ledger() if isinstance(before, RuntimeMetrics) else list(before)
    )
    after_rows = (
        after.request_ledger() if isinstance(after, RuntimeMetrics) else list(after)
    )
    rows: list[dict[str, Any]] = []
    for index in range(max(len(before_rows), len(after_rows))):
        old = before_rows[index] if index < len(before_rows) else None
        new = after_rows[index] if index < len(after_rows) else None
        old_layers = dict((old or {}).get("layers") or {})
        new_layers = dict((new or {}).get("layers") or {})
        layer_keys = sorted(set(old_layers) | set(new_layers))
        rows.append(
            {
                "index": index + 1,
                "request_id": (new or old or {}).get("request_id", ""),
                "before": old,
                "after": new,
                "layer_delta": {
                    key: int(new_layers.get(key, 0)) - int(old_layers.get(key, 0))
                    for key in layer_keys
                },
                "estimated_total_delta": int((new or {}).get("estimated_total", 0))
                - int((old or {}).get("estimated_total", 0)),
            }
        )
    return rows


__all__ = [
    "MetricEvent",
    "RequestRecord",
    "RuntimeMetrics",
    "STANDARD_LAYERS",
    "compare_request_ledgers",
    "first_dynamic_change",
    "hash_prefix",
    "prefix_version",
    "segment_hashes",
]
