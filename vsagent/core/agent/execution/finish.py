"""子任务的结束声明：完成程度、缺口与阻塞原因。

子 agent 的正文是给人看的，报告要的是可核对的字段。这份声明由子 agent 在
收尾时显式登记，父会话只读这一份，不再从中文句子里猜「它是不是被卡住了」。
框架仍会用交付条件复核：声明 completed 但正文与产物都对不上时降级。

声明挂在会话上（`Session.finish_declaration`），随状态文件写盘；重启恢复后
两类状态与缺口不丢。
"""

from __future__ import annotations

from typing import Any

from vsagent.core.agent.tools import Tool, ToolError, ToolResult, ToolSpec

# 子任务能自己声明的程度。取消是外部事件，由框架判定，不让孩子自己报。
FINISH_STATUSES: tuple[str, ...] = ("completed", "partial", "blocked", "failed")


def _text_list(value: Any, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ToolError(f"{name} 应当是字符串数组。")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ToolError(f"{name} 里每一项必须是非空字符串。")
        text = item.strip()
        if text not in out:
            out.append(text)
    return out


def _text(value: Any, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ToolError(f"{name} 应当是字符串。")
    return value.strip()


class FinishTaskTool(Tool):
    """结束本次委派：结构化说明做到哪、还差什么。"""

    spec = ToolSpec(
        name="finish_task",
        description=(
            "结束本次委派任务前，登记完成程度与缺口。主控按这份声明判断能否交付，"
            "不再从正文措辞里猜。\n"
            "status：completed（用户要求全部满足）、partial（有可用结果但仍有缺口）、"
            "blocked（缺少必要输入或前置条件，无法继续）、failed（执行失败且没有可用结果）。\n"
            "completed：已满足的要求或已交付物，逐条写；gaps：仍未满足的要求，逐条写；"
            "blocked 时用 blocked_reason 写缺少的必要条件及影响；next_action 写解除阻塞后"
            "先做什么。声明 completed 时不要留 gaps；声明 blocked 时必须写 blocked_reason。\n"
            "只登记事实，不要用程序退出或文件生成代替完成判断。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": list(FINISH_STATUSES),
                    "description": "本次任务的完成程度",
                },
                "summary": {
                    "type": "string",
                    "description": "可交付概要：一两句话说清交出了什么；摘要超长时主控优先用它",
                },
                "completed": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "已满足的要求或已交付物，逐条写",
                },
                "gaps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "仍未满足的用户要求，逐条写",
                },
                "blocked_reason": {
                    "type": "string",
                    "description": "status=blocked 时必填：缺少的必要条件及影响",
                },
                "next_action": {
                    "type": "string",
                    "description": "下一步先做什么；没有时留空",
                },
            },
            "required": ["status"],
            "additionalProperties": False,
        },
    )

    session_argument = "session"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        session = arguments["session"]
        if int(getattr(session, "depth", 0) or 0) <= 0:
            raise ToolError("finish_task 只用于子任务：主控用最终回答交付，不登记子任务状态。")
        raw_status = arguments.get("status")
        if not isinstance(raw_status, str) or raw_status not in FINISH_STATUSES:
            raise ToolError(
                f"status 必须是 {'/'.join(FINISH_STATUSES)} 之一，收到 {raw_status!r}。"
            )
        status = raw_status
        summary = _text(arguments.get("summary"), "summary")
        completed = _text_list(arguments.get("completed"), "completed")
        gaps = _text_list(arguments.get("gaps"), "gaps")
        blocked_reason = _text(arguments.get("blocked_reason"), "blocked_reason")
        next_action = _text(arguments.get("next_action"), "next_action")

        if status == "completed" and gaps:
            raise ToolError(
                "声明 completed 却列了 gaps：有缺口就登记 partial，不要两头都占。"
            )
        if status == "blocked" and not blocked_reason:
            raise ToolError("声明 blocked 必须写 blocked_reason：缺少什么、影响什么。")

        declaration = {
            "status": status,
            "summary": summary,
            "completed": completed,
            "gaps": gaps,
            "blocked_reason": blocked_reason,
            "next_action": next_action,
            "invocation_id": str(getattr(session, "invocation_id", "") or ""),
            "attempt": int(getattr(session, "task_attempt", 0) or 0),
        }
        session.finish_declaration = declaration
        session.touch()
        lines = [f"已登记完成程度：{status}"]
        if completed:
            lines.append("已完成：" + "；".join(completed))
        if gaps:
            lines.append("缺口：" + "；".join(gaps))
        if blocked_reason:
            lines.append("阻塞：" + blocked_reason)
        if next_action:
            lines.append("下一步：" + next_action)
        return ToolResult(
            output="\n".join(lines),
            meta={**declaration, "finish_task": True},
        )
