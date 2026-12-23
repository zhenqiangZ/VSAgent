"""常驻核心工具的那一份装配清单。

**顺序就是请求体里的顺序**，模型按它挑工具，所以这里只排一次、由应用与判据
共同读取，不各写一份。加一个常驻工具只改这里与 `roles/agents.toml`。

与领域工具的分界：这些工具一步都不缺席；`domain/` 下的工具由 `FAMILIES`
每个角色的可见清单由 `roles/agents.toml` 决定。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .domain.export import OpenViewerTool, RecordViewPageTool, WriteRunTool
from .domain.research_decision import RecordResearchDecisionTool
from .domain.screening import RecordScreeningPlanTool
from .domain.survey import SurveyStructuresTool
from .execution.finish import FinishTaskTool
from vsagent.core.agent.state.adopt import AdoptHypothesisTool
from vsagent.core.agent.state.event_log import domain_tools as event_tools
from vsagent.core.agent.state.history import SearchHistoryTool
from vsagent.core.agent.state.hypothesis import HypothesisTool
from vsagent.core.agent.state.memory import RecallTool, RememberTool
from vsagent.core.agent.execution.spawn import DispatchCampaignTool
from vsagent.core.agent.state.task import TaskTool
from .tools import BashTool, GrepTool, PatchTool, ReadTool, ReadTurnTool, Tool, WriteTool


def build_core_tools(
    *,
    root: Path,
    memory: Any,
    sessions: Any,
    bash_timeout: int,
    allow_agents: bool = True,
) -> list[Tool]:
    """按装配顺序返回全部常驻工具。

    `allow_agents` 只决定派发工具在不在：子 agent 的注册表里没有
    `dispatch_campaign`，模型连名字都看不到。
    其余工具两者的清单相同，差异由档位在装配处过滤。
    """
    # `cwd=root` 只服务无会话的直接调用与显式软件维护；任务会话在
    # `Tool.execute(session=...)` 中改用任务工作区，不能靠这个默认值工作。
    tools: list[Tool] = [
        BashTool(cwd=root, timeout=bash_timeout),
        ReadTool(cwd=root),
        WriteTool(cwd=root),
        PatchTool(cwd=root),
        GrepTool(cwd=root),
        RememberTool(memory),
        RecallTool(memory),
        # 任务状态与假设都挂在会话上，由内核每次调用现取，不需要传东西进来。
        TaskTool(),
        # 子任务的结束声明；主控名单里没有它，装配后也看不到。
        FinishTaskTool(),
        HypothesisTool(),
        # 结构全景：常驻注册，按角色名单决定可见性；是否取数由当前任务与授权决定。
        SurveyStructuresTool(),
        ReadTurnTool(),
        SearchHistoryTool(sessions),
    ]
    tools.extend(event_tools(sessions))
    tools.extend([WriteRunTool(), OpenViewerTool(), RecordViewPageTool()])
    if allow_agents:
        tools.append(DispatchCampaignTool())
        # 筛选策略产物由主控按需登记；子会话没有这个权限，不该看见它。
        tools.append(RecordScreeningPlanTool())
        # 机制报告里的提案只有主控能导入正式假设；子会话不能自己把提案升级。
        tools.append(AdoptHypothesisTool())
        # 研究方向与终止只由主控记录；子会话只交报告，不替主控改路线。
        tools.append(RecordResearchDecisionTool())
    return tools
