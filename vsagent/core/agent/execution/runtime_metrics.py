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
        }


@dataclass
class RuntimeMetrics:
    """Per-turn audit ledger; in memory only and safe to log without正文."""

    session_id: str = ""
    task_id: str = ""
    turn_id: str = ""
    role: str = ""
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
            "counts": self.counts(),
            "events": [event.as_dict() for event in self.events],
        }

    def render(self) -> str:
        """Compact, non-sensitive summary for a receipt or test."""
        pieces = [f"{kind}={count}" for kind, count in sorted(self.counts().items())]
        return " ".join(pieces) or "no observations"


__all__ = ["MetricEvent", "RuntimeMetrics"]
