"""校验器：在执行前后拿已有事实判一次。

四个入口，按发生顺序：

- `tool_guard`：这一步的工具在不在这个角色的名单里；
- `output_contract`：每种交付物按什么方式验；
- `acceptance`：子任务收口时按 `AgentTask.acceptance_criteria` 逐条判定；
- `inputs`：输入句柄还在不在、是否还能用。

子任务验收仍按当次 `AgentTask` 的显式条件执行。
"""

from __future__ import annotations

from typing import Any

from vsagent.core.agent.roles.contracts import AgentTask
from . import acceptance, output_contract, tool_guard
from .base import DEFAULT_MODE, ENV, MODES, Finding, Verdict, mode_from_env

__all__ = [
    "DEFAULT_MODE",
    "ENV",
    "MODES",
    "Finding",
    "Verdict",
    "tool_guard",
    "check_tool",
    "check_acceptance",
    "mode_from_env",
]


def check_acceptance(
    task: AgentTask | None,
    *,
    report: Any = None,
    ledger: Any = None,
    workspace: Any = None,
    approvals: Any = None,
    session: Any = None,
) -> acceptance.Acceptance:
    """子任务收口时的合同验收。按任务自己的条件判，不按角色说明书代判。"""
    return acceptance.check(
        task,
        report=report,
        ledger=ledger,
        workspace=workspace,
        approvals=approvals,
        session=session,
    )


def check_tool(
    tool_name: str,
    *,
    allowed: Any = None,
) -> Verdict:
    """一次工具调用前的名单判定。

    任务前置检查依赖任务规格的状态与输入；任务规格移除后，输入可用性由
    `validators.inputs` 在实际引用处核对，不再在这里读一份规格。
    """
    return Verdict(tuple(tool_guard.check(tool_name, allowed)))
