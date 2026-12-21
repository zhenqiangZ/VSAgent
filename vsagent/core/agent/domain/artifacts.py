from __future__ import annotations

import asyncio
from typing import Any

from vsagent.core.agent.state.ledger import Entry, LedgerError, SessionLedger
from ..tools import Tool, ToolResult, ToolSpec


def _brief(entries: list[Entry], *, limit: int = 12) -> str:
    lines = [
        f"- {entry.handle}：{entry.status}（{entry.invalid_reason or entry.summary}）"
        for entry in entries[:limit]
    ]
    if len(entries) > limit:
        lines.append(f"…（共 {len(entries)} 项，此处只列前 {limit} 项）")
    return "\n".join(lines)


class InvalidateArtifactTool(Tool):
    """把产物标为失效，并默认连同血缘下游一起失效。只改登记状态，不删文件。"""

    spec = ToolSpec(
        name="invalidate_artifact",
        description=(
            "一个对象被证伪或不再适用时，怎么让它和下游一起退出可用状态？\n"
            "输入：handle 填要失效的对象，reason 写明原因；cascade 默认 true，连同下游一起失效。\n"
            "输出：失效了哪些条目；文件与血缘保留，供事后追溯。\n"
            "边界：不删除任何文件。只是替代关系用 supersede_artifact，不要用这一件。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "handle": {
                    "type": "string",
                    "description": "要失效的 handle，例如 artifact#5",
                },
                "reason": {
                    "type": "string",
                    "description": "为什么失效；下游条目会带上这句原因",
                },
                "cascade": {
                    "type": "boolean",
                    "description": "是否连同血缘下游一起失效，默认 true",
                },
            },
            "required": ["handle", "reason"],
            "additionalProperties": False,
        },
    )
    primary_argument = "handle"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：invalidate_artifact 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        handle = str(arguments.get("handle") or "").strip()
        reason = str(arguments.get("reason") or "").strip()
        cascade = True if arguments.get("cascade") is None else bool(arguments.get("cascade"))
        try:
            changed = await asyncio.to_thread(
                ledger.invalidate, handle, reason, cascade=cascade
            )
        except LedgerError as error:
            return ToolResult(output=str(error), failed=True)
        if not changed:
            return ToolResult(output=f"{handle} 已经是失效或归档状态，没有改动。")
        return ToolResult(
            output=(
                f"已把 {handle} 标为失效，共影响 {len(changed)} 项：\n{_brief(changed)}\n"
                "文件与血缘都还在；下游任务重新派发时会看到这些条目不可用。"
            ),
            meta={"invalidated": [str(item.handle) for item in changed]},
        )


class SupersedeArtifactTool(Tool):
    """用新对象替代旧对象；下游改为待重新验证。"""

    spec = ToolSpec(
        name="supersede_artifact",
        description=(
            "同一个科研对象重新算了一版、旧版还留着时，怎么建立替代关系？\n"
            "输入：old 是旧 handle，new 是新 handle；reason 说明为什么替代。\n"
            "输出：旧版转为被替代，新版记录替代来源，下游转为待重新验证。\n"
            "边界：不删除旧文件；下游恢复可用要重新跑或显式 revalidate_artifact。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "old": {"type": "string", "description": "被替代的旧 handle"},
                "new": {"type": "string", "description": "替代它的新 handle"},
                "reason": {"type": "string", "description": "替代原因"},
            },
            "required": ["old", "new"],
            "additionalProperties": False,
        },
    )
    primary_argument = "old"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：supersede_artifact 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        old = str(arguments.get("old") or "").strip()
        new = str(arguments.get("new") or "").strip()
        reason = str(arguments.get("reason") or "").strip()
        try:
            changed = await asyncio.to_thread(ledger.supersede, old, new, reason)
        except LedgerError as error:
            return ToolResult(output=str(error), failed=True)
        return ToolResult(
            output=(
                f"已用 {new} 替代 {old}，共影响 {len(changed)} 项：\n{_brief(changed)}\n"
                "下游条目需要重新验证或重跑；旧产物文件保留。"
            ),
            meta={"superseded": old, "by": new},
        )


class ArchiveArtifactTool(Tool):
    """归档：退出当前候选，历史与文件保留。"""

    spec = ToolSpec(
        name="archive_artifact",
        description=(
            "一个对象不再参与当前研究、但历史结论还要保留时，怎么只让它退出候选？\n"
            "输入：handle 与可选的 reason。\n"
            "输出：条目转为归档，不再出现在默认清单里。\n"
            "边界：归档不等于证伪；确认对象错误请用 invalidate_artifact。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "handle": {"type": "string", "description": "要归档的 handle"},
                "reason": {"type": "string", "description": "归档原因"},
            },
            "required": ["handle"],
            "additionalProperties": False,
        },
    )
    primary_argument = "handle"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：archive_artifact 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        handle = str(arguments.get("handle") or "").strip()
        reason = str(arguments.get("reason") or "").strip()
        try:
            entry = await asyncio.to_thread(ledger.archive, handle, reason)
        except LedgerError as error:
            return ToolResult(output=str(error), failed=True)
        return ToolResult(
            output=f"已归档 {entry.handle}。文件与血缘保留，默认清单不再列出。",
            meta={"handle": str(entry.handle), "status": entry.status},
        )


class RevalidateArtifactTool(Tool):
    """把临时或待重新验证的对象恢复为可用，必须写明依据。"""

    spec = ToolSpec(
        name="revalidate_artifact",
        description=(
            "临时产物或上游被替代后的旧产物，经确认仍然可用时，怎么恢复它的状态？\n"
            "输入：handle 与 basis（依据：看了什么、为什么仍可用）；by 可选，记录操作者。\n"
            "输出：条目回到 active；上游已失效时拒绝恢复。\n"
            "边界：只有 provisional 与 needs_revalidation 能恢复；active 不需要这一步。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "handle": {"type": "string", "description": "要恢复的 handle"},
                "basis": {
                    "type": "string",
                    "description": "恢复依据，必须写清检查了什么",
                },
                "by": {"type": "string", "description": "操作者或角色名，可选"},
            },
            "required": ["handle", "basis"],
            "additionalProperties": False,
        },
    )
    primary_argument = "handle"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：revalidate_artifact 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        handle = str(arguments.get("handle") or "").strip()
        basis = str(arguments.get("basis") or "").strip()
        by = str(arguments.get("by") or "").strip()
        try:
            entry = await asyncio.to_thread(ledger.revalidate, handle, basis, by=by)
        except LedgerError as error:
            return ToolResult(output=str(error), failed=True)
        return ToolResult(
            output=f"{entry.handle} 已恢复为 active。依据：{entry.revalidation_basis}",
            meta={"handle": str(entry.handle), "status": entry.status},
        )


def domain_tools() -> list[Tool]:
    return [
        InvalidateArtifactTool(),
        SupersedeArtifactTool(),
        ArchiveArtifactTool(),
        RevalidateArtifactTool(),
    ]


if __name__ == "__main__":
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
