"""Synthetic permission-selection test double for RT5 parallel fixtures.

READ-ONLY SHARED FIXTURE - NOT PRODUCTION CODE.

This module models only the event vocabulary needed by RT5-P00's permission
fixture (``permission.ask`` / ``permission.displayed`` / user choice
``once|task|deny`` / grant hit).  It intentionally does not import or mirror
VSAgent's production permission implementation.

All identifiers and scopes are synthetic.  Tests may use this double to check
their own adapters without touching real approvals or real user data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CHOICES = ("once", "task", "deny")


@dataclass
class PermissionDouble:
    """Record-only event double; never grants anything to production code."""

    events: list[dict[str, Any]] = field(default_factory=list)
    _grants: set[str] = field(default_factory=set)
    _once_allow: set[str] = field(default_factory=set)

    def _emit(self, event: str, **payload: Any) -> dict[str, Any]:
        row = {"event": event, **payload}
        self.events.append(row)
        return row

    def ask(self, request_id: str, tool: str, scope_id: str) -> dict[str, Any]:
        return self._emit("permission.ask", request_id=request_id, tool=tool,
                          scope_id=scope_id, choices=list(CHOICES))

    def displayed(self, request_id: str, sequence: int) -> dict[str, Any]:
        return self._emit("permission.displayed", request_id=request_id, sequence=sequence)

    def choose(self, request_id: str, scope_id: str, choice: str) -> dict[str, Any]:
        if choice not in CHOICES:
            raise ValueError(f"unknown synthetic choice: {choice!r}")
        event = self._emit("permission.choice", request_id=request_id,
                           scope_id=scope_id, selected=choice)
        if choice == "task":
            self._grants.add(scope_id)
            self._emit("permission.grant.created", request_id=request_id, scope_id=scope_id)
        elif choice == "once":
            self._once_allow.add(request_id)
        return event

    def execute(self, request_id: str, tool: str, scope_id: str, sequence: int) -> dict[str, Any]:
        grant_hit = scope_id in self._grants
        allowed = grant_hit or request_id in self._once_allow
        if request_id in self._once_allow:
            self._once_allow.discard(request_id)
        return self._emit(f"{tool}.execute", request_id=request_id, scope_id=scope_id,
                          sequence=sequence, grant_hit=grant_hit, allowed=allowed)

    def revoke(self, scope_id: str) -> dict[str, Any]:
        self._grants.discard(scope_id)
        return self._emit("permission.grant.revoked", scope_id=scope_id)

    def trace(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self.events:
            name = row["event"]
            counts[name] = counts.get(name, 0) + 1
        counts["grant_hits"] = sum(1 for row in self.events if row.get("grant_hit") is True)
        counts["allowed"] = sum(1 for row in self.events if row.get("allowed") is True)
        counts["denied"] = sum(1 for row in self.events if row.get("allowed") is False)
        return counts

    def replay(self, script: dict[str, Any]) -> list[dict[str, Any]]:
        """Replay the synthetic event script and return this double's events."""
        for item in script.get("events", []):
            event = item.get("event")
            if event == "permission.ask":
                self.ask(item["request_id"], item["tool"], item["scope_id"])
            elif event == "permission.displayed":
                self.displayed(item["request_id"], int(item["sequence"]))
            elif event == "permission.choice":
                self.choose(item["request_id"], item["scope_id"], item["selected"])
            elif event == "permission.grant.revoked":
                self.revoke(item["scope_id"])
            elif event in {"bash.execute", "write.execute"}:
                self.execute(item["request_id"], event.split(".", 1)[0],
                             item.get("scope_id", "scope_ws_1"), int(item.get("sequence", 1)))
        return list(self.events)
