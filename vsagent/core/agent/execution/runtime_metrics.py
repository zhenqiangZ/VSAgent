"""Low-sensitivity runtime audit records for one session turn.

Metrics answer a narrower question than logs: what was requested, what was
actually executed or injected, and why.  They never store message text, tool
output, prompts, file contents or credentials.  A missing observation is
``unknown``/``not_available``; it is never converted into a zero count.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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
    _seen: set[tuple[str, str, str, int]] = field(default_factory=set, init=False)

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
            )
        )
        return True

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


__all__ = ["MetricEvent", "RuntimeMetrics"]
