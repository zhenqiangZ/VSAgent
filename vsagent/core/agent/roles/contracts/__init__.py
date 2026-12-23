"""协议层：角色任务与报告的形状。

这一层只定义**形状**，不执行任何动作，也不依赖运行期模块。下游按它填数据，
上游按它做校验；改形状要同步升 `SCHEMA_VERSION`。

    AgentTask    派给一个专业 Agent 的一份任务
    AgentReport  它交回来的结构化结果
"""

from vsagent.core.agent.roles.contracts.agent import (
    ACCEPTANCE_KINDS,
    AGENT_TASK_STATUSES,
    EXECUTION_STATUSES,
    TASK_STATUSES,
    AgentReport,
    AgentTask,
)
from vsagent.core.agent.roles.contracts.base import SCHEMA_VERSION, ContractError

__all__ = [
    "ACCEPTANCE_KINDS",
    "AGENT_TASK_STATUSES",
    "AgentReport",
    "AgentTask",
    "ContractError",
    "EXECUTION_STATUSES",
    "SCHEMA_VERSION",
    "TASK_STATUSES",
]
