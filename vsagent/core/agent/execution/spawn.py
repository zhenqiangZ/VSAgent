"""子 agent 的派发：把父会话的一段消息复制成一条独立会话，并交给它一个任务。

这个模块放两样东西：

- `fork_messages`：纯数据复制，不碰事件、不碰界面；
- `DispatchCampaignTool`：唯一的派发工具，按任务规格派给专业角色，并等它们全部结束。

真正「起一条后台任务」的是 `AgentHost`（`host.py`）。分开的理由和 `task.py`
一样：工具层不该知道怎么调度，调度层也不该知道模型的参数长什么样。
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from vsagent.core.models import Message, Part, PartType, Session, TaskState
from vsagent.core.agent.execution import campaign_state
from vsagent.core.agent.execution.projection import RolePlan
from vsagent.core.agent.planning.decision import active_roles, completed_roles
from vsagent.core.agent.planning.input_binding import bind as bind_inputs
from vsagent.core.agent.planning.input_binding import prune_task_inputs
from vsagent.core.agent.roles import catalog
from vsagent.core.agent.roles.contracts.task import (
    ACCEPTANCE_KINDS,
    CANDIDATE_OBJECTIVES,
    LIGAND_SOURCE_KINDS,
    SCREENING_STRATEGIES,
    screening_plan_line,
)
from vsagent.core.agent.roles.prompt import MODEL_OUTPUT_LIMIT, estimate_tokens, translate_message
from vsagent.core.agent.roles.templates import outputs_for
from vsagent.core.agent.state.ledger import SessionLedger
from vsagent.core.agent.tools import Tool, ToolError, ToolResult, ToolSpec

# 预览有效期：过了这段时间，计划按当时规格编的假设可能已经不成立，
# 确认时要求重新预览，不静默套用一份旧计划。
PREVIEW_TTL = 30 * 60

# 复制时跳过的 Part：它们是「上一轮怎么跑的」过程标记，不是对话内容。
# 留着会让子 agent 的历史里出现一堆别人的 step 编号，既占额度又误导。
# AGENT 是父会话里的派发标记（点一下进另一个子 agent），更不该跟着复制：
# 复制过去之后，子 agent 的界面里会多出一条指向兄弟会话的紫色行。
SKIPPED_PARTS = frozenset(    {
        PartType.STEP_START,
        PartType.STEP_FINISH,
        PartType.RETRY,
        PartType.COMPACTION,
        PartType.AGENT,
        # 父会话的意图解析：子 agent 的任务书由父会话重写，带上这一段只会
        # 让它看见一份不是自己的任务规格。
        PartType.ROUTE,
    }
)

# 复制区间最多占可用上下文的比例。超过就从最早的消息开始丢。
# 取 0.6 而不是 0.9：子 agent 还要留出工具定义、任务书与自己干活的额度。
SEED_RATIO = 0.6


def _message_tokens(message: Message) -> int:
    """一条消息按模型看到的那一份估算 token。"""
    return estimate_tokens(json.dumps(translate_message(message), ensure_ascii=False))


def fork_messages(
    parent: Session,
    child: Session,
    start: int,
    end: int,
    budget: int,
    *,
    constraints: Iterable[str] | None = None,
    goal: str = "",
) -> tuple[int, int]:
    """把父会话 `[start, end)` 复制进子会话，返回 (复制条数, 因预算丢掉的条数)。

    **每条消息、每个 Part 都重新生成 ID**：ID 序列是全局的，复用会让两个会话里
    出现同号的 message/part，事件路由与 `part_by_id` 都会指错。

    `constraints` 给了就只写这一份；留 `None` 时沿用旧行为，复制父会话的约束。
    结构化派发要给，因为每个角色只该看到自己那几条；自由文本派发没有任务书，
    沿用父会话的约束才有内容。`goal` 留空时用子会话标题。
    """
    start = max(0, min(start, len(parent.messages)))
    end = max(start, min(end, len(parent.messages)))
    picked = list(parent.messages[start:end])

    dropped = 0
    total = sum(_message_tokens(message) for message in picked)
    # 至少留最后一条：任务书之前总得有一句父会话的上下文，
    # 全丢光的话子 agent 只剩一句「任务」，与「复制这段历史」的预期相反。
    while len(picked) > 1 and total > budget:
        total -= _message_tokens(picked[0])
        picked.pop(0)
        dropped += 1

    for message in picked:
        copy = Message(
            role=message.role,
            session_id=child.id,
            created_at=message.created_at,
            model_id=message.model_id,
            provider_id=message.provider_id,
        )
        for part in message.parts:
            if part.type in SKIPPED_PARTS:
                continue
            copy.add_part(
                Part(
                    type=part.type,
                    text=part.text,
                    tool_name=part.tool_name,
                    tool_status=part.tool_status,
                    tool_input=dict(part.tool_input),
                    tool_output=part.tool_output,
                    file_path=part.file_path,
                    agent_name=part.agent_name,
                    permission=part.permission,
                    patch_added=part.patch_added,
                    patch_removed=part.patch_removed,
                    timestamp=part.timestamp,
                )
            )
        # 一条只剩过程标记的消息没有内容可复制，跳过；否则子会话里会出现空壳消息。
        if copy.parts:
            child.add_message(copy)

    # 任务状态只继承用户约束：那是用户提的要求，复制过去仍然生效。
    # 目标、进度与阻塞属于父会话自己的任务，照搬会让子 agent 以为那些也是它的。
    # 结构化派发给 constraints 时不再复制父会话的整份清单：每个角色只该看到
    # 自己那几条，否则一句只针对口袋的要求会跟着所有子 agent 跑。
    if constraints is None:
        child.task_state.constraints = list(parent.task_state.constraints)
    else:
        child.task_state.constraints = list(constraints)
    child.task_state.goal = goal.strip() or child.title
    child.seed_start = start
    child.seed_end = end
    return len(picked), dropped


def task_preamble(
    parent: Session,
    start: int,
    end: int,
    dropped: int = 0,
    digest: str = "",
) -> str:
    """子 agent 的第一段话：它从哪来、要做什么、不能做什么。

    写成用户消息而不是系统提示：它只该在子会话的第一轮出现，
    进稳定前缀的话会一直跟着这个子 agent 的每一次请求。

    `digest` 是父会话的工作区索引（`SessionLedger.digest()`），**只在没复制历史
    时才给**：fork 过来的子会话在历史里已经见过那些 handle，再列一遍是重复；
    而 fresh 的只带着任务书，不给它就得自己调一次 `registry`，白烧一步。
    """
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime())
    lines = [
        "[子 agent 任务]",
        f"你是从父会话「{parent.title}」在 {stamp} 分出的子 agent。",
    ]
    copied = max(0, end - start - dropped)
    if copied:
        lines.append(f"父会话第 {end - copied + 1}–{end} 条消息已作为上文复制过来。")
    else:
        lines.append("没有复制父会话的历史，你只带着这份任务书开始。")
        if digest.strip():
            lines.append("父会话现在的工作区（handle 可以直接用）：")
            lines.append(digest.strip())
    if dropped:
        lines.append(f"其中更早的 {dropped} 条消息因上下文预算没有复制。")
    lines.extend(
        [
            "你不能再创建新的子 agent；需要拆分时把建议写进结论。",
            "你与父会话共享工作目录、runs/ 与登记表，handle 可以直接引用。",
            "完成后给出结论；有产物与来源就写清楚，没做到的部分如实说明。",
        ]
    )
    return "\n".join(lines)


def _reusable_records(
    records: Iterable[dict[str, Any]], ledger: SessionLedger
) -> list[dict[str, Any]]:
    """完成记录里的输入与产物都还能用时才拿来复用。"""
    from vsagent.core.agent.validators import inputs as input_check

    out: list[dict[str, Any]] = []
    for record in records:
        if str(record.get("status") or "done") != "done":
            continue
        if str(record.get("stale_reason") or "").strip():
            continue
        if str(record.get("report_status") or "") in (
            "partial",
            "failed",
            "cancelled",
        ):
            continue
        values = list((record.get("inputs") or {}).values())
        if input_check.unusable(
            values, ledger, fingerprints=record.get("fingerprints") or {}
        ):
            continue
        out.append(record)
    return out


def _existing_inputs(ledger: SessionLedger, spec: Any = None) -> dict[str, str]:
    """登记表里已经齐了的输入，交给路由，别再补一遍上游。

    只报**唯一可用**的候选。同一受体有多个可用口袋、或同一位点有多份准备受体时，
    这里不替任务挑一个：让路由补 pocket 角色，或者让 Principal 在任务里写出
    具体句柄。上一版取 `pockets[-1]`，等于用登记顺序替科研判断做决定。

    任务写了 `site` 时按位点收窄；收窄后仍不唯一就不报。
    """
    current = ledger.current_receptor()
    if current is None:
        return {}
    ledger.reconcile()
    entries = [
        entry
        for entry in ledger.find()
        if entry.file_state == "ok"
    ]
    available = getattr(spec, "available_inputs", None) or {}
    wanted_site = str(available.get("site") or "").strip()
    pockets = [
        entry
        for entry in entries
        if entry.handle.kind == "artifact"
        and str(entry.meta.get("kind") or "") == "pocket"
        and str(entry.meta.get("receptor") or "") == str(current)
        and (not wanted_site or entry.site == wanted_site)
    ]
    provided: dict[str, str] = {}
    if len(pockets) == 1:
        provided["pocket"] = str(pockets[0].handle)

    receptors = [
        entry
        for entry in entries
        if entry.handle.kind == "receptor"
        and str(entry.meta.get("stage") or "") == "prepared"
        and str(entry.meta.get("prepared_from") or "") == str(current)
        and (not wanted_site or entry.site == wanted_site)
    ]
    ligands = [
        entry
        for entry in entries
        if entry.handle.kind == "ligandset"
        and str(entry.meta.get("stage") or "") == "prepared"
    ]
    if len(receptors) == 1 and len(ligands) == 1:
        provided["prepared_receptor"] = str(receptors[0].handle)
        provided["prepared_ligand_set"] = str(ligands[0].handle)
    return provided


class DispatchCampaignTool(Tool):
    """按当前任务规格发起一次多角色执行。

    这是**唯一**的派发入口：角色与依赖都由任务规格与角色前置算出来，工具由每个角色的配置决定；
    `roles` 只能从计划里减，加角色要先改任务规格。子 agent 之间不递归派发，深度守卫在下面。
    """

    spec = ToolSpec(
        name="dispatch_campaign",
        description=(
            "当任务规格已经明确、需要专业角色分工时，用这个工具排一次计划并派发。"
            "它按任务规格里的子目标决定派谁、谁等谁，能并行的并行。`roles` 只能从计划里选子集"
            "（上游会自动补上），不能加计划外的角色；只选一个角色时 `task` 可以改写任务书。\n"
            "用户追加的工作不在任务规格里时，用 `task_patch` 补进去；"
            "预览不写盘，confirm=true 才写进规格。\n"
            "`constraints` 由你按每个角色这一段的任务写：键是角色名或 global，值是要求原文。"
            "它不从父会话自动抄；没写的角色只带角色说明书里的固定限制。"
            "confirm=true 时必填，没有额外限制就传 {}。\n"
            "任务规格里没有子目标的角色（包括路由自动补出来的上游）要写 `plans`"
            "（每个角色一段 goals），否则 confirm=true 会拒绝派发。"
            "已有子目标的角色也可补写，只增不减。\n"
            "任务书只写目标、背景、输入引用与限制。需要特定产物或格式，写进 goals 或 "
            "constraints。\n"
            "一次调用能做完、或下一步要用你此刻的推理时不要派（子 agent 看不到你的推理）；"
            "缺任务规格时先让用户说清目标、对象与限制。\n"
            "登记表里当前受体名下已有的口袋、准备好的受体与配体集算已给出，不再补上游；"
            "要重做某一步，把它写进任务规格的 roles 里。\n"
            "confirm=false 只返回计划预览（角色、谁等谁），不建会话、不跑计算；"
            "用户同意后再用 confirm=true。同一会话同时只能有一场；计划里已经跑完的"
            "角色再派一次会开新的子会话，不会把上一轮的结论原样带回来。\n"
            "confirm=true 会一直等到所有子 agent 结束，再带回每个角色的结论与报告判定；"
            "用户中断时这场执行连子 agent 一起停。\n"
            "副作用：每个角色新建一个子会话，产物写进共享的运行目录与登记表。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "confirm": {
                    "type": "boolean",
                    "description": (
                        "false=只预览计划（推荐）；true=真正启动并等全部结束。"
                        "必填，无默认值。示例：{\"confirm\": false}"
                    ),
                },
                "roles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "只派这几种角色（括号内的名字，如 pocket）；上游会自动补上。"
                        "计划外的角色会被拒绝，加角色用 task_patch 补子目标。"
                        "不给则整份计划都派"
                    ),
                },
                "task_patch": {
                    "type": "object",
                    "description": (
                        "补进任务规格的增量。子目标、约束、排除项与输入只增不减；"
                        "set_screening_plan 替换当前筛选策略。换目标走 modify。"
                    ),
                    "properties": {
                        "add_subgoals": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "agent": {
                                        "type": "string",
                                        "enum": list(catalog.AGENTS),
                                    },
                                    "goal": {
                                        "type": "string",
                                        "description": "一句话子目标",
                                    },
                                    "stage": {
                                        "type": "string",
                                        "description": "可省略",
                                    },
                                    "inputs": {
                                        "type": "array",
                                        "items": {
                                            "type": "string",
                                            "enum": list(catalog.SUBGOAL_INPUT_KEYS),
                                        },
                                        "description": "需要的输入键，决定补哪些上游",
                                    },
                                },
                                "required": ["agent", "goal"],
                                "additionalProperties": False,
                            },
                        },
                        "add_constraints": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "新要求",
                        },
                        "add_exclusions": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "新禁止项",
                        },
                        "add_inputs": {
                            "type": "object",
                            "description": "键与 route_intent 的 inputs 一致",
                        },
                        "set_screening_plan": {
                            "type": "object",
                            "description": (
                                "替换当前筛选策略。空对象表示清空。策略变化必须在 "
                                "revision_note 写清原因；主策略与配体来源至少写一项"
                            ),
                            "properties": {
                                "primary_strategy": {
                                    "type": "string",
                                    "enum": list(SCREENING_STRATEGIES),
                                },
                                "supporting_strategies": {
                                    "type": "array",
                                    "items": {
                                        "type": "string",
                                        "enum": list(SCREENING_STRATEGIES),
                                    },
                                },
                                "ligand_sources": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "source": {
                                                "type": "string",
                                                "enum": list(LIGAND_SOURCE_KINDS),
                                            },
                                            "label": {
                                                "type": "string",
                                                "description": "具体库名或来源名称，可省略",
                                            },
                                            "rationale": {
                                                "type": "string",
                                                "description": "为什么用这个来源",
                                            },
                                            "evidence_refs": {
                                                "type": "array",
                                                "items": {"type": "string"},
                                            },
                                        },
                                        "required": ["source", "rationale"],
                                        "additionalProperties": False,
                                    },
                                },
                                "candidate_objectives": {
                                    "type": "array",
                                    "items": {
                                        "type": "string",
                                        "enum": list(CANDIDATE_OBJECTIVES),
                                    },
                                },
                                "strategy_rationale": {
                                    "type": "string",
                                    "description": "写主策略或配体来源时必填",
                                },
                                "revision_note": {
                                    "type": "string",
                                    "description": "策略变化的原因；首次写入可省略",
                                },
                            },
                            "additionalProperties": False,
                        },
                    },
                    "additionalProperties": False,
                },
                "preview_id": {
                    "type": "string",
                    "description": (
                        "confirm=false 返回的预览编号（pv_ 开头）。确认时带上它；"
                        "不带编号时 confirm=true 直接按当前计划启动"
                    ),
                },
                "constraints": {
                    "type": "object",
                    "description": (
                        "每个子 agent 的限制。键是角色名（如 pocket）或 global（写给所有角色），"
                        "值是字符串数组。confirm=true 时必填，没有就传 {}"
                    ),
                    "additionalProperties": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "task": {
                    "type": "string",
                    "description": (
                        "自定义任务书，只给 roles 指定的那一个角色用；"
                        "不给则按子目标自动拼。同一个角色不要再写 plans.goals"
                    ),
                },
                "plans": {
                    "type": "object",
                    "description": (
                        "按角色补写的计划。键是这次要派的角色名；每格写 goals。"
                        "acceptance_criteria 可留作主控核对，不下发子 agent。"
                        "只影响这次投影，不写回规格"
                    ),
                    "additionalProperties": {
                        "type": "object",
                        "properties": {
                            "goals": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "acceptance_criteria": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "kind": {
                                            "type": "string",
                                            "enum": list(ACCEPTANCE_KINDS),
                                        },
                                        "target": {
                                            "type": "string",
                                            "description": (
                                                "固定写法：artifact:pockets、handle:receptor、"
                                                "path:runs、approval:受体准备确认；"
                                                "evidence_ref 写证据来源，"
                                                "review_required 写要评审的问题"
                                            ),
                                        },
                                        "output": {
                                            "type": "string",
                                            "description": "这条检查对应的交付物，必须是该角色的交付物",
                                        },
                                        "metric": {
                                            "type": "string",
                                            "description": "batch_coverage/batch_quality 比的指标",
                                        },
                                        "expected": {
                                            "type": "integer",
                                            "minimum": 1,
                                            "description": "batch_coverage 要求的数量",
                                        },
                                        "min_rate": {
                                            "type": "number",
                                            "minimum": 0,
                                            "maximum": 1,
                                            "description": "batch_quality 要求的最低比率",
                                        },
                                    },
                                    "required": ["kind", "target"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "additionalProperties": False,
                    },
                },
                "timeout": {
                    "type": "number",
                    "description": (
                        "整场最多等多少分钟（1–720）。留空按每个角色说明书里的时限；"
                        "到点未完成记失败，不再等"
                    ),
                },
            },
            "required": ["confirm"],
            "additionalProperties": False,
        },
    )

    session_argument = "session"
    spawn_argument = "spawner"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from vsagent.core.agent.planning.agent_router import (
            AgentRouter,
            missing_prerequisites,
        )
        from vsagent.core.agent.planning.task_compiler import (
            CompileError,
            TaskCompiler,
            TaskPatch,
        )
        from vsagent.core.agent.roles.contracts import TaskSpec
        from vsagent.core.agent.roles.contracts.base import ContractError
        from vsagent.core.agent.execution.coordinator import Coordinator, build_tasks
        from vsagent.core.agent.execution.dispatcher import AgentDispatcher
        from vsagent.core.agent.execution.scheduler import AgentScheduler

        session: Session = arguments["session"]
        host = arguments["spawner"]
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output=(
                    "内核装配问题：dispatch_campaign 需要一个会话登记表，"
                    "但这次调用没有拿到。"
                ),
                failed=True,
            )
        if session.depth >= 1:
            raise ToolError(
                "子 agent 不能发起多角色执行：把这一段做完，把结论交回父会话。"
            )
        blocked = str(getattr(session, "route_blocked_reason", "") or "").strip()
        if blocked:
            raise ToolError(f"这一轮不能派发：{blocked}")
        if not session.task_spec:
            raise ToolError(
                "还没有任务规格，不能发起多角色执行。先调用 route_intent，"
                "把 task_relation 写成 new（上一轮若只是方案，不会留下任务规格），"
                "写清目标、对象、限制与 operations，再派发。"
            )
        try:
            spec = TaskSpec.from_dict(session.task_spec)
        except Exception as error:  # noqa: BLE001 - 坏状态当成"读不出来"，不往外抛协议错误
            raise ToolError(f"当前任务规格读不出来：{error}") from error

        base_spec = spec
        preview_id_arg = str(arguments.get("preview_id") or "").strip()
        raw_patch = arguments.get("task_patch")
        used_preview = ""
        if raw_patch is None and arguments.get("confirm"):
            used_preview, entry = _resolve_preview(session, base_spec, preview_id_arg)
            if entry is not None:
                raw_patch = entry.get("patch")
                if preview_id_arg:
                    arguments = dict(arguments)
                    for key, value in (entry.get("options") or {}).items():
                        arguments.setdefault(key, value)
        affected: tuple[str, ...] = ()
        if raw_patch is not None:
            # 修订只算在这一次调用里；预览与确认都按修订后的规格排，写盘留到确认之后。
            try:
                patch = TaskPatch.from_dict(raw_patch)
                compiled = TaskCompiler().apply_patch(spec, patch)
            except (ContractError, CompileError) as error:
                raise ToolError(f"task_patch 用不了：{error}") from error
            spec = compiled.task
            affected = compiled.affected_roles

        state = getattr(session, "task_state", None)
        # 预检要看用户请求里的原始输入；裁剪会把失效或缺失的句柄提前丢掉，
        # 后面就查不出这类问题。计划与绑定仍使用裁剪后的规格。
        precheck_spec = spec
        spec = prune_task_inputs(spec, ledger)
        records = list(getattr(state, "completed", ()) or ())
        relation = str(getattr(session, "route_relation", "") or "")
        if relation == "new":
            # 新任务不再复用任何旧工作项。
            records = []
        elif relation == "modify":
            # 修改任务只保留仍匹配当前子目标的记录。
            from vsagent.core.agent.planning.decision import record_covers_subgoal

            records = [
                row
                for row in records
                if any(record_covers_subgoal(row, goal) for goal in spec.subgoals)
            ]
        elif affected:
            from vsagent.core.agent.planning.decision import record_covers_subgoal

            affected_goals = tuple(getattr(compiled, "affected_goals", ()) or ())
            if affected_goals:
                records = [
                    row
                    for row in records
                    if str(row.get("goal_id") or "") not in affected_goals
                ]
            else:
                records = [
                    row
                    for row in records
                    if not (
                        row.get("role") in affected
                        and not any(
                            record_covers_subgoal(row, goal)
                            for goal in spec.subgoals
                        )
                    )
                ]
        records = _reusable_records(records, ledger)
        satisfied = completed_roles(records, spec)
        active = active_roles(spec.roles, records, relation, task=spec)
        reused = [role for role in spec.roles if role not in active and role in satisfied]
        provided = _existing_inputs(ledger, spec)
        bindings = bind_inputs(spec, ledger, provided)
        routing = AgentRouter().route(
            spec,
            provided=provided,
            active_roles=active,
            satisfied_roles=satisfied,
            bindings=bindings,
        )
        roles = _requested_roles(arguments)
        if roles:
            # 计划是这一轮的边界：roles 只能从里面减，不能加。
            # 计划外的角色没有子目标与限制，派出去只能重复父任务。
            from vsagent.core.agent.roles import catalog

            unknown = [role for role in roles if role not in catalog.AGENTS]
            if unknown:
                raise ToolError(
                    f"没有这个角色：{'、'.join(unknown)}。"
                    f"可用：{'、'.join(catalog.AGENTS)}"
                )
            outside = [
                role for role in roles if role not in routing.plan.selected_agents
            ]
            if outside:
                plan_roles = "、".join(routing.plan.selected_agents)
                reused_text = "、".join(reused)
                suffix = (
                    f"（已完成并复用：{reused_text}；先补新子目标再派）"
                    if reused_text
                    else ""
                )
                plan_line = (
                    f"这次计划只有 {plan_roles}"
                    if plan_roles
                    else "这份计划里没有待派的角色"
                )
                raise ToolError(
                    f"这个角色不在这份计划里：{'、'.join(outside)}。"
                    f"{plan_line}{suffix}。"
                    "要加角色，用 task_patch 把对应的子目标写进任务规格，"
                    "不要用 roles 硬加。"
                )
        custom = str(arguments.get("task") or "").strip()
        # 限制由父 agent 在派发这一刻按角色写；不再从父会话的任务状态里按前缀挑。
        from vsagent.core.agent.execution.projection import select_roles

        chosen = (
            select_roles(routing.plan, roles)
            if roles
            else list(routing.plan.selected_agents)
        )
        written = _written_constraints(arguments.get("constraints"), chosen)
        if written is None and arguments.get("confirm"):
            raise ToolError(
                "派发前要写清楚每个子 agent 的限制。"
                "按角色写成一张表，键是角色名或 global，值是字符串数组；"
                "这一场没有额外限制就传 {}。"
            )
        plans = _role_plans(arguments.get("plans"), chosen, spec)
        single = list(roles) if roles is not None else list(routing.plan.selected_agents)
        if custom and len(single) == 1:
            target = single[0]
            planned = plans.get(target) if plans else None
            if planned is not None and planned.goals:
                raise ToolError(
                    f"task 与 plans[\"{target}\"].goals 只能留一个："
                    "自定义任务书已经替代了这个角色的子目标"
                )
        tasks, warnings = build_tasks(
            routing.plan,
            spec,
            roles=roles,
            task=custom,
            constraints=written,
            role_plans=plans,
        )
        # 路由那边的告警也要带上：补派了哪些计划外角色、补了哪些前置，都在那里。
        warnings = list(routing.warnings) + list(warnings)
        if not tasks:
            if reused:
                raise ToolError(
                    "这份任务里有角色已经完成，这一轮没有剩下可派的："
                    + "、".join(reused)
                    + "。它们留在任务范围里，产物按已有上游复用；"
                    "要重新执行，先改任务目标或补新的子目标。"
                )
            raise ToolError(
                "这份任务规格里没有可派的角色：先确认要查什么、要交什么，再发起。"
            )
        if custom:
            # 按**请求的**角色判，不按补完上游后的任务数：请求一个下游角色时，
            # 上游是按依赖补进来的，不该因此把这条路堵死（P-83）。
            if len(single) != 1:
                names = "、".join(single)
                raise ToolError(
                    f"自定义任务书一次只给一个角色；现在指定了 {len(single)} 个"
                    f"（{names}）。用 roles 指定是哪一个，或去掉 task。"
                )
        covered = {str(row.get("agent") or "") for row in spec.subgoals}
        covered.update(role for role, plan in (plans or {}).items() if plan.goals)
        if custom and len(single) == 1:
            covered.add(single[0])
        missing_plan = [task.role for task in tasks if task.role not in covered]
        if missing_plan and arguments.get("confirm"):
            raise ToolError(
                "这些角色没有子目标，不能直接派发："
                + "、".join(missing_plan)
                + "。任务规格没写子目标的角色（包括路由补出来的上游）都要在 `plans` 里写 goals，"
                "再调用一次。"
            )
        requested_agents = (
            set(roles)
            if roles
            else {str(row.get("agent") or "") for row in spec.subgoals}
        )
        auto_roles = [
            role
            for role in routing.plan.selected_agents
            if role not in requested_agents
        ]
        preview = _campaign_preview(
            routing.plan,
            tasks,
            warnings,
            reused=reused,
            spec=spec,
            patch=raw_patch if isinstance(raw_patch, dict) else None,
            auto_roles=auto_roles,
        )
        if raw_patch is not None:
            preview += (
                f"\n这次带了任务修订：确认后写进任务规格（第 {spec.revision} 版），"
                "新增子目标涉及的角色的旧完成记录会失效。"
            )
        if written is None and spec.constraints:
            # 预览时还没写限制：把任务规格里的原话摆出来，提醒它按角色重写。
            # 这些原话不会自己流进任务书——那正是这次改动要去掉的「拼接」。
            preview += (
                "\n任务规格里还有这些要求："
                + "；".join(spec.constraints[:6])
                + "\n确认时按角色写进 constraints；不写不会下发给子 agent。"
            )
        minutes = _campaign_timeout(arguments.get("timeout"))
        if minutes:
            preview += f"\n整场上限：{minutes:g} 分钟，到点未完成记失败。"
        # 前置不齐的节点不能派：调度器没有任何东西可以喂给它，跑起来也只是空转。
        # 只判**这次要派的角色**——只派上游时，另一个分支缺前置不该拦这一场。
        missing = missing_prerequisites(
            routing.plan,
            [task.role for task in tasks],
            task=spec,
            bindings=bindings,
        )
        if missing:
            blocked = (
                "**不可派发：缺前置产物**\n- "
                + "\n- ".join(missing)
                + "\n先把缺的那一步加进计划（重新解析意图或补子目标），"
                "或者只派已经齐了的上游角色。"
            )
            if not arguments.get("confirm"):
                # 预演不建会话，留着让用户看见「本来要派谁、卡在哪」。
                return ToolResult(
                    output=preview + "\n\n" + blocked,
                    meta={"confirm": False, "agents": len(tasks), "blocked": True},
                )
            raise ToolError(blocked)
        from vsagent.core.agent.validators.precheck import precheck

        checked = precheck(
            precheck_spec,
            ledger,
            bindings=bindings,
            roles=[task.role for task in tasks],
            planned_roles=routing.plan.selected_agents,
            provided=provided,
        )
        if checked.issues:
            lines = checked.blockers()
            if isinstance(state, TaskState):
                kept = [
                    item
                    for item in state.blockers
                    if not str(item).startswith("预检：")
                ]
                state.apply(blockers=[*lines, *kept])
                session.touch()
            blocked_text = (
                "**不可派发：输入预检未通过**\n- "
                + "\n- ".join(lines)
                + "\n按每条的处理建议修正输入后再预览或确认。"
            )
            preview = preview + "\n\n" + blocked_text
            if not arguments.get("confirm"):
                return ToolResult(
                    output=preview,
                    meta={
                        "confirm": False,
                        "agents": len(tasks),
                        "blocked": True,
                        "issues": checked.as_dict()["issues"],
                    },
                )
            raise ToolError(blocked_text)
        unbound = [
            str(item)
            for item in warnings
            if getattr(item, "code", "") == "input_unbound"
        ]
        if unbound:
            blocked_text = (
                "**不可派发：输入绑定没有通过**\n- "
                + "\n- ".join(unbound)
                + "\n按每条保留一个有效句柄，或改对输入键后再预览或确认。"
            )
            preview = preview + "\n\n" + blocked_text
            if not arguments.get("confirm"):
                return ToolResult(
                    output=preview,
                    meta={
                        "confirm": False,
                        "agents": len(tasks),
                        "blocked": True,
                    },
                )
            raise ToolError(blocked_text)
        # 计划编出来了：这一步就是「排计划」。预演也算——它确实排了一遍。
        _advance_state(session, campaign_state.PLANNING)
        if not arguments.get("confirm"):
            # 没有补丁的预览也要留编号：模型确认时需要一个能回传的凭据，
            # 只给「计划 task_xxx」会让它把任务编号当成预览编号。
            preview_id = _store_preview(
                session,
                base_spec,
                raw_patch,
                affected=affected,
                tasks=tasks,
                arguments=arguments,
            )
            preview += (
                f"\n预览编号：{preview_id}。确认时带上它；"
                "不带编号直接 confirm=true 也会按当前计划启动。"
            )
            return ToolResult(
                output=preview + "\n\n这只是预览。确认之后用 confirm=true 启动。",
                meta={
                    "confirm": False,
                    "agents": len(tasks),
                    "preview_id": preview_id,
                },
            )
        if host.campaign_running(session.id):
            stale = campaign_state.PlanStamp(
                session.campaign_task_id, session.campaign_revision
            ).stale_reason(spec.task_id, spec.revision)
            if stale:
                raise ToolError(
                    f"{stale}。现在这一场还在跑，先让用户决定要不要停："
                    "停下之后按新规格重新发起。"
                )
            raise ToolError(
                "这个会话已经有一场多角色执行在跑：等它结束，不要重复发起。"
            )

        if raw_patch is not None or spec.to_dict() != base_spec.to_dict():
            # 预览不写盘；过了「已经有一场在跑」这道检查才写规格，免得预演一次版本就涨。
            # 失效标注放在启动之前：子会话跑完后会追加新的完成记录，之后再标就误伤了。
            session.task_spec = spec.to_dict()
            if affected and isinstance(state, TaskState):
                state.invalidate_completed(affected, "任务修订追加了子目标")
            session.touch()

        _advance_state(session, campaign_state.DELEGATING)
        from vsagent.core.agent.execution.reports import prepare_report_dir

        # 目录在开跑前就建：写不进去属于启动条件不成立，不该等整场跑完才报错，
        # 那时子 agent 的结论已经花掉了，父会话却只拿到一个工具失败。
        prepare_report_dir(session)
        coordinator = Coordinator(AgentScheduler(AgentDispatcher(host)))
        # 这一场真正派出的子会话号。收报告时按它取，不能按任务号或计划号取：
        # 延续任务再次派发会开新的子会话，旧的那几个也带着同一个计划号。
        dispatched: list[str] = []
        started = host.start_campaign(
            session,
            coordinator.run(
                session,
                routing.plan,
                spec,
                timeout=(minutes * 60 if minutes else None),
                roles=roles,
                task=custom,
                constraints=written,
                role_plans=plans,
                on_dispatch=lambda task, child: dispatched.append(child.id),
                bindings=bindings,
            ),
            on_done=lambda campaign: _record_campaign(
                session, campaign, ledger, spec=spec, bindings=bindings
            ),
        )
        if not started:
            raise ToolError("启动失败：这个会话已经有一场多角色执行在跑。")
        if used_preview:
            session.preview_cache.pop(used_preview, None)
        # 记下这份计划是按哪一版规格编的。之后用户改口，拿它比一次就知道该不该作废。
        session.campaign_task_id = routing.plan.task_id
        session.campaign_revision = spec.revision
        campaign, error, cancelled = await host.wait_campaign(session.id)
        children = _campaign_children(session, host, dispatched)
        repair_notes: list[str] = []
        if not cancelled and not error and campaign is not None:
            campaign, children, repair_notes = await _auto_repair(
                session,
                host,
                coordinator,
                routing.plan,
                campaign,
                children,
                dispatched,
                spec=spec,
                custom=custom,
                written=written,
                plans=plans,
                ledger=ledger,
                bindings=bindings,
            )
        if cancelled:
            saved, _, index = _write_reports(session, children, routing.plan.task_id)
            return ToolResult(
                output=(
                    preview
                    + "\n\n已中断：这场执行和它派出的子 agent 都停了。"
                    "需要继续时，让用户重新确认后再派一次。"
                    + _saved_lines(children, saved, index)
                ),
                meta={
                    "confirm": True,
                    "agents": len(tasks),
                    "task_id": routing.plan.task_id,
                    "cancelled": True,
                    "outcomes": _dispatch_outcomes(None, children),
                    "pending": _pending_roles(tasks, children),
                },
            )
        if error or campaign is None:
            saved, _, index = _write_reports(session, children, routing.plan.task_id)
            return ToolResult(
                output=(
                    preview
                    + f"\n\n战役没有正常结束：{error or '没有拿到结果'}"
                    "。子任务的状态在任务状态与右侧子 agent 列表里，不要直接重派。"
                    + _saved_lines(children, saved, index)
                ),
                meta={
                    "confirm": True,
                    "agents": len(tasks),
                    "task_id": routing.plan.task_id,
                    "error": error,
                    "outcomes": _dispatch_outcomes(None, children),
                    "pending": _pending_roles(tasks, children),
                },
            )
        body, evidence = _campaign_result(session, children, campaign)
        if repair_notes:
            body += "\n\n自动修复：\n- " + "\n- ".join(repair_notes)
        return ToolResult(
            output=preview + "\n\n" + body,
            meta={
                "confirm": True,
                "agents": len(tasks),
                "task_id": routing.plan.task_id,
                "evidence": evidence,
                "outcomes": _dispatch_outcomes(campaign, children),
                "pending": list(campaign.pending),
                "repair": repair_notes,
            },
        )


def _campaign_children(
    session: Session, host: Any, dispatched: Iterable[str]
) -> list[Session]:
    """这一场真正派出的子会话，按创建时间排序。

    按派发时记下的会话号取。同一份计划下的旧子会话也带着相同的任务号与
    计划号，按它们筛选会把上一轮的会话一起收进这一场的报告里。
    """
    wanted = set(dispatched)
    children = [
        child for child in host.children_of(session.id) if child.id in wanted
    ]
    children.sort(key=lambda item: item.created_at)
    return children


def _dispatch_outcomes(
    campaign: Any, children: Iterable[Session]
) -> list[dict[str, Any]]:
    """这一场每个子任务的结局；没有战役对象时按子会话状态退回。"""
    schedule = getattr(campaign, "schedule", None) if campaign is not None else None
    if schedule is not None:
        roles = {task.task_id: task.role for task in campaign.tasks}
        children_by_task = {child.task_id: child for child in children if child.task_id}
        rows: list[dict[str, Any]] = []
        for task_id, outcome in schedule.outcomes.items():
            problems = list(outcome.problems)
            advisories = list(outcome.advisories)
            child = children_by_task.get(task_id)
            if child is not None and child.status_note:
                # 调度器记的是报告缺了什么，真正让子会话失败的那句在状态说明里；
                # 两处都带上，父 agent 才知道是接口断了还是结论没写清。
                # 报告已交付、只是收尾失败时放提示，不混进「没做完」的原因。
                target = advisories if outcome.status == "done" else problems
                if child.status_note not in target:
                    target.append(child.status_note)
            rows.append(
                {
                    "task_id": task_id,
                    "role": roles.get(task_id, ""),
                    "status": outcome.status,
                    "session_id": outcome.session_id,
                    "problems": problems,
                    "advisories": advisories,
                }
            )
        return rows
    rows = []
    for child in children:
        status = (
            child.status
            if child.status in ("done", "failed", "cancelled")
            else "failed"
        )
        problems = [child.status_note] if child.status_note else []
        if status == "failed" and not problems:
            problems = [f"子会话停在 {child.status or '未知状态'}"]
        rows.append(
            {
                "task_id": child.task_id,
                "role": child.agent_role,
                "status": status,
                "session_id": child.id,
                "problems": problems,
                "advisories": [],
            }
        )
    return rows


def _pending_roles(tasks: Iterable[Any], children: Iterable[Session]) -> list[str]:
    """这一场没有派出子会话的任务角色。"""
    dispatched = {child.task_id for child in children if child.task_id}
    return [task.role for task in tasks if task.task_id not in dispatched]


def _built_report(child: Session) -> Any:
    """给一个子会话建报告。自由文本派发或角色不认识时返回 None。"""
    from vsagent.core.agent.roles.profiles import profile
    from vsagent.core.agent.execution.reports import build

    if not child.agent_role:
        return None
    try:
        spec = profile(child.agent_role)
    except KeyError:
        return None
    return build(
        child, spec, task_id=child.task_id, campaign_id=child.campaign_id
    )


def _write_reports(
    session: Session, children: Iterable[Session], key: str
) -> tuple[dict[str, str], dict[str, Any], str]:
    """每个子会话写一份完整报告，再写这一场的索引。

    返回（子会话 id 到路径, 子会话 id 到报告, 索引路径）。报告只建一次：
    列表、证据与磁盘那一份用的是同一个判定结果。
    """
    from vsagent.core.agent.execution.reports import save_index, save_report

    paths: dict[str, str] = {}
    built: dict[str, Any] = {}
    for child in children:
        report = _built_report(child)
        built[child.id] = report
        paths[child.id] = save_report(
            session, child, _report_markdown(session, child, report)
        )
    index = save_index(session, _report_index(session, children, paths), key)
    return paths, built, index


def _saved_lines(
    children: Iterable[Session], paths: dict[str, str], index: str
) -> str:
    """中断或出错时附在结果后面：报告已经收下，在哪读。"""
    if not paths:
        return ""
    lines = [f"\n子 agent 的报告已经写好，全文索引：{index}"]
    for child in children:
        path = paths.get(child.id, "")
        if path:
            lines.append(f"- {child.id}（{_status_text(child.status)}）：{path}")
    return "\n".join(lines)


def _campaign_result(
    session: Session, children: list[Session], campaign: Any
) -> tuple[str, list[dict]]:
    """一场战役结束后给父会话看的那一段：每个角色交了什么都写清楚。"""
    # 先给每一份报告写文件：下面的条目会被 1500 token 的预算整段切掉，
    # 磁盘上的那份不会。超过 MAX_REPORTS 的子 agent 也因此有全文可读。
    paths, built, index = _write_reports(session, children, campaign.plan.task_id)
    schedule = getattr(campaign, "schedule", None)
    outcomes_by_session = {
        str(outcome.session_id): outcome
        for outcome in (getattr(schedule, "outcomes", {}) or {}).values()
        if str(getattr(outcome, "session_id", "") or "")
    }
    lines: list[str] = [
        f"已全部结束：{campaign.dispatched()} 个角色（计划 {campaign.plan.task_id}）",
        (
            f"全文索引：{index}（摘要已列出结论、限制与章节目录；"
            "只有核对具体数值、原文或引文时，才按行号用 read 读取对应区间）"
        ),
    ]
    evidence: list[dict] = []
    for child in children[:MAX_REPORTS]:
        status = "待开始" if child.has_pending_prompt else _status_text(child.status)
        report = built.get(child.id)
        outcome = outcomes_by_session.get(child.id)
        if (
            child.status == "failed"
            and report is not None
            and bool(getattr(report, "acceptable", False))
        ):
            # 报告已经过验收，失败只在收尾请求上。这里写「完成」，
            # 明细里的「说明」仍然保留原始错误。
            status = "完成（收尾失败）"
        lines.append(
            f"■「{child.title}」（{child.id}）"
            f"　{status} · {len(child.messages)} 条 · "
            f"{child.total_tokens()} tok"
        )
        if child.status_note:
            lines.append(f"  说明：{child.status_note}")
        if outcome is not None:
            if outcome.problems:
                lines.append("  问题：" + "；".join(outcome.problems[:3]))
            if outcome.advisories:
                lines.append("  提示：" + "；".join(outcome.advisories[:2]))
        result = _last_result(child)
        lines.append(
            "  结论：" + (result.replace("\n", "\n  ") if result else "（还没有回复）")
        )
        if child.agent_role and child.status in ("done", "failed", "cancelled"):
            lines.extend(_report_lines(child, built[child.id]))
            evidence.extend(_report_evidence(child, built[child.id]))
        path = paths.get(child.id, "")
        if path:
            lines.append(f"  报告文件：{path}")
            directory = _report_directory_line(path)
            if directory:
                lines.append("  " + directory)
        files = _output_files(child)
        if files:
            shown = "、".join(files[:5])
            if len(files) > 5:
                shown += f" 等 {len(files)} 个"
            lines.append(f"  产出文件：{shown}")
    if len(children) > MAX_REPORTS:
        lines.append(
            f"（还有 {len(children) - MAX_REPORTS} 个子 agent 没列，"
            f"全文都在索引里）"
        )
    pending = list(getattr(campaign, "pending", ()) or ())
    if pending:
        lines.append(f"计划里还有没派的角色：{'、'.join(pending)}")
    return _cap_report("\n".join(lines), index=index), evidence


def _campaign_timeout(raw: Any) -> float:
    """整场上限（分钟）。0 表示没给；超过一天按一天算。

    不合法的值当没给：宁可跑完，也不要因为一个字符串把整次派发拒掉。
    """
    if raw is None:
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return 0.0
    return min(720.0, value)


def _requested_roles(arguments: dict[str, Any]) -> list[str] | None:
    """解析 `roles`。不给返回 None；给了只校验形状，角色名在 `run` 里对计划判。

    `roles` 只做减法：可以少派计划里的角色，不能加计划外的角色。
    """
    raw = arguments.get("roles")
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise ToolError('roles 要写成数组，例如 ["pocket"]')
    roles = [str(item).strip() for item in raw if str(item).strip()]
    if not roles:
        raise ToolError("roles 里没有有效的角色名")
    return roles


def _role_plans(
    raw: Any, chosen: Iterable[str], spec: Any
) -> dict[str, RolePlan] | None:
    """把派发时补写的计划理成 {角色: RolePlan}。没写返回 None。

    键只认这一场实际派发的角色。验收条件指向的交付物必须是这个角色这一场
    实际要交的；只有一个交付物时可以省 `output`，多个就必须写明，不替它猜。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ToolError(
            'plans 要写成一张表，例如 {"prepare": {"goals": ["准备受体与配体"]}}'
        )

    names = list(chosen)
    out: dict[str, RolePlan] = {}
    for key, value in raw.items():
        role = str(key).strip()
        if not role:
            raise ToolError("plans 的键要是角色名，不能是空串")
        if role not in names:
            if role in catalog.AGENTS:
                raise ToolError(
                    f"这次不派 {role}，写计划也没有人去执行。"
                    f"这次派的是：{'、'.join(names)}"
                )
            raise ToolError(f"没有这个角色：{role}。可用：{'、'.join(catalog.AGENTS)}")
        if not isinstance(value, dict):
            raise ToolError(f"plans 里 {role} 的值要写成对象")
        extra = set(value) - {"goals", "acceptance_criteria"}
        if extra:
            raise ToolError(
                f"plans 里 {role} 有不认识的字段：{'、'.join(sorted(extra))}；"
                "可用 goals、acceptance_criteria"
            )
        goals_raw = value.get("goals") or []
        if isinstance(goals_raw, str):
            goals_raw = [goals_raw]
        if not isinstance(goals_raw, (list, tuple)) or any(
            not isinstance(item, str) for item in goals_raw
        ):
            raise ToolError(f"plans 里 {role}.goals 要写成字符串数组")
        goals = tuple(item.strip() for item in goals_raw if item.strip())

        rows = value.get("acceptance_criteria") or []
        if not isinstance(rows, (list, tuple)):
            raise ToolError(f"plans 里 {role}.acceptance_criteria 要写成数组")
        outputs = outputs_for(role, spec.subgoals, spec.required_outputs)
        criteria: list[dict[str, str]] = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ToolError(
                    f"plans 里 {role}.acceptance_criteria[{index}] 要写成对象"
                )
            extra = set(row) - {"kind", "target", "output", "metric", "expected", "min_rate"}
            if extra:
                raise ToolError(
                    f"plans 里 {role}.acceptance_criteria[{index}] 有不认识的字段："
                    f"{'、'.join(sorted(extra))}"
                )
            kind = str(row.get("kind") or "").strip()
            if kind not in ACCEPTANCE_KINDS:
                raise ToolError(
                    f"plans 里 {role}.acceptance_criteria[{index}].kind 不认识：{kind!r}。"
                    f"可用：{'、'.join(ACCEPTANCE_KINDS)}"
                )
            target = str(row.get("target") or "").strip()
            if not target:
                raise ToolError(
                    f"plans 里 {role}.acceptance_criteria[{index}].target 不能为空"
                )
            output = str(row.get("output") or "").strip()
            if output:
                if not outputs:
                    raise ToolError(
                        f"plans 里 {role}.acceptance_criteria[{index}] 不能挂验收条件："
                        f"{role} 这一场没有固定交付物。把验收写到下游角色，或省略 "
                        "acceptance_criteria。"
                    )
                if output not in outputs:
                    raise ToolError(
                        f"plans 里 {role}.acceptance_criteria[{index}].output 不在"
                        f"这个角色的交付物里：{output!r}。"
                        f"可用：{'、'.join(outputs)}"
                    )
            elif not outputs:
                raise ToolError(
                    f"plans 里 {role}.acceptance_criteria[{index}] 不能挂验收条件："
                    f"{role} 这一场没有固定交付物。把验收写到下游角色，或省略 "
                    "acceptance_criteria。"
                )
            elif len(outputs) == 1:
                output = outputs[0]
            else:
                raise ToolError(
                    f"plans 里 {role}.acceptance_criteria[{index}] 要写明 output，"
                    f"这个角色有多个交付物：{'、'.join(outputs)}"
                )
            criteria.append(
                {
                    key: row[key]
                    for key in ("kind", "target", "output", "metric", "expected", "min_rate")
                    if key in row
                }
            )
        if not goals and not criteria:
            raise ToolError(
                f"plans 里 {role} 是空的：goals 与 acceptance_criteria 至少写一项"
            )
        out[role] = RolePlan(
            goals=goals,
            acceptance_criteria=tuple(criteria),
        )
    return out


def _written_constraints(
    raw: Any, chosen: Iterable[str]
) -> dict[str, list[str]] | None:
    """把父 agent 写的 `constraints` 理成 {角色: [正文]}。没写返回 None。

    键只认这一场实际派发的角色或 global。写错当场报出来：这些限制会进每个子
    agent 的任务书，收下一个没人执行或拼错的键，等于让模型以为它已经交代过了。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ToolError(
            'constraints 要写成一张表，例如 {"pocket": ["只用实验结构"], '
            '"global": ["只用已上市药物"]}'
        )
    from vsagent.core.agent.execution.projection import GLOBAL_CONSTRAINT
    from vsagent.core.agent.roles import catalog

    names = list(chosen)
    out: dict[str, list[str]] = {}
    for key, value in raw.items():
        name = str(key).strip()
        if not name:
            raise ToolError("constraints 的键要是角色名或 global，不能是空串")
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, (list, tuple)) or any(
            not isinstance(item, str) for item in value
        ):
            raise ToolError(f"constraints 里 {name} 的值要写成字符串数组")
        items = [item.strip() for item in value if item.strip()]
        if not items:
            continue
        if name.casefold() in (GLOBAL_CONSTRAINT, "全局"):
            kind = GLOBAL_CONSTRAINT
        elif name in names:
            kind = name
        elif name in catalog.AGENTS:
            raise ToolError(
                f"这次不派 {name}，写给它也没有人去执行。"
                f"这次派的是：{'、'.join(names)}"
            )
        else:
            raise ToolError(f"没有这个角色：{name}。可用：{'、'.join(catalog.AGENTS)}")
        out[kind] = out.get(kind, []) + items
    return out


def _advance_state(session: Session, target: str) -> str:
    """推进战役状态，返回跳不过去的理由（能跳时为空串）。

    跳不过去不改状态：这是记账，不是闸门。真正需要拦住的情形（重复派发、
    计划作废）由调用方单独判，不靠状态机兜。
    """
    state, reason = campaign_state.soft_advance(session.campaign_state, target)
    session.campaign_state = state
    return reason


def _prune_previews(session: Session) -> None:
    now = time.time()
    for key in list(session.preview_cache):
        if float(session.preview_cache[key].get("expires_at") or 0) <= now:
            session.preview_cache.pop(key, None)


def _store_preview(
    session: Session,
    base: Any,
    patch: Any,
    *,
    affected: Iterable[str],
    tasks: list[Any],
    arguments: dict[str, Any] | None = None,
) -> str:
    """把这次预览暂存下来，返回预览编号。

    有补丁时存补丁，没有补丁时也留一条基准记录：确认要能核对规格版本，
    不能让模型拿任务编号当预览编号猜。确认时按当前规格重算，规格变了就拒绝旧预览。
    显式传入的确认参数一并保留，带预览编号确认时不必整段重传。
    """
    _prune_previews(session)
    preview_id = f"pv_{uuid.uuid4().hex[:8]}"
    now = time.time()
    options = {
        key: arguments[key]
        for key in ("constraints", "plans", "roles", "task", "timeout")
        if arguments is not None and key in arguments
    }
    session.preview_cache[preview_id] = {
        "task_id": str(getattr(base, "task_id", "") or ""),
        "revision": int(getattr(base, "revision", 0) or 0),
        "patch": dict(patch) if isinstance(patch, dict) else None,
        "options": options,
        "affected": list(affected),
        "agents": len(tasks),
        "created_at": now,
        "expires_at": now + PREVIEW_TTL,
    }
    return preview_id


def _resolve_preview(
    session: Session,
    spec: Any,
    preview_id: str,
) -> tuple[str, dict[str, Any] | None]:
    """确认时取回预览补丁。没有可用预览时返回空串与 None。

    显式给了编号却找不到、或规格已经变了，直接报错；没给编号而同时有多份
    不同的待确认补丁时，也报错要求指定，不替用户猜。
    """
    _prune_previews(session)
    cache = session.preview_cache
    wanted = str(preview_id or "").strip()
    if wanted:
        entry = cache.get(wanted)
        if entry is None:
            if not wanted.startswith("pv_"):
                raise ToolError(
                    f"{wanted} 不是预览编号：预览编号以 pv_ 开头，由 confirm=false 返回。"
                )
            raise ToolError(
                f"预览 {wanted} 找不到或已经过期：重新用 confirm=false 预览一次。"
            )
        if (
            str(entry.get("task_id") or "") != spec.task_id
            or int(entry.get("revision") or 0) != spec.revision
        ):
            cache.pop(wanted, None)
            raise ToolError(
                "这份预览是按另一版任务规格排的：重新预览，再确认。"
            )
        return wanted, entry
    matching = [
        key
        for key, entry in cache.items()
        if str(entry.get("task_id") or "") == spec.task_id
        and int(entry.get("revision") or 0) == spec.revision
    ]
    if not matching:
        return "", None
    signatures = {
        json.dumps(
            cache[key].get("patch"),
            ensure_ascii=False,
            sort_keys=True,
        )
        for key in matching
    }
    if len(signatures) > 1:
        raise ToolError(
            "有多个待确认的预览，补丁不一样：确认时带上 preview_id 指定用哪一份。"
        )
    key = max(matching, key=lambda item: float(cache[item].get("created_at") or 0))
    return key, cache[key]


def _campaign_preview(
    plan: Any,
    tasks: list[Any],
    warnings: Iterable[Any],
    *,
    reused: Iterable[str] = (),
    spec: Any = None,
    patch: Any = None,
    auto_roles: Iterable[str] = (),
) -> str:
    """派发前的预演：派谁、谁等谁。不查状态，只说计划本身。

    导入放在函数里：`coordinator` → `scheduler` → `dispatcher` → `host` 这条链
    会绕回本模块，放在文件顶部就成了循环导入。
    """
    from vsagent.core.agent.roles.profiles import role_label

    roles = {task.task_id: task.role for task in tasks}
    lines = [f"这次会派 {len(tasks)} 个角色（计划 {plan.task_id}）："]
    reused = [str(role) for role in reused]
    if reused:
        lines.insert(
            0,
            "已完成并复用："
            + "、".join(f"{role_label(role)}（{role}）" for role in reused),
        )
    for task in tasks:
        goal = task.objective
        if len(goal) > 40:
            goal = goal[:40] + "…"
        waits = "、".join(
            role_label(roles.get(dep, dep)) for dep in task.dependencies
        )
        tail = f"；等 {waits}" if waits else ""
        lines.append(f"- {role_label(task.role)}（{task.role}）：{goal}{tail}")
    stage_lines = []
    for task in tasks:
        stages = catalog.ROLE_STAGES.get(task.role, ())
        if stages:
            stage_lines.append(
                f"- {role_label(task.role)}（{task.role}）：{'、'.join(stages)}"
            )
    if stage_lines:
        lines.append("可选阶段：")
        lines.extend(stage_lines)
    if spec is not None and spec.subgoals:
        lines.append(
            "已有子目标："
            + "；".join(
                f"{row.get('agent')}：{row.get('goal')}" for row in spec.subgoals
            )
        )
    if spec is not None and spec.screening_plan:
        line = screening_plan_line(spec.screening_plan)
        if line:
            lines.append("筛选策略：" + line)
    elif spec is not None and any(
        task.role in ("docking", "affinity", "analysis") for task in tasks
    ):
        lines.append(
            "这次计划包含筛选用途的角色，但任务规格里还没有 screening_plan；"
            "确认前建议先用 task_patch.set_screening_plan 写清策略与来源。"
        )
    fresh = list((patch or {}).get("add_subgoals") or ())
    if fresh:
        lines.append(
            "本次修订追加："
            + "；".join(f"{row.get('agent')}：{row.get('goal')}" for row in fresh)
        )
    auto = [role_label(role) + f"（{role}）" for role in auto_roles]
    if auto:
        lines.append("自动补的上游：" + "、".join(auto))
    if warnings:
        lines.extend(f"注意：{item}" for item in warnings)
    dispatched = {task.role for task in tasks}
    reused_set = set(reused)
    pending = [
        role
        for role in plan.selected_agents
        if role not in dispatched and role not in reused_set
    ]
    if pending:
        # 按子集派发时，计划里剩下的角色不会自己跑；不说的话，主 agent 会以为
        # 整场已经跑完（2026-11-13 的 HA2 会话就是这样漏掉准备与对接的）。
        lines.append(
            "计划里还有没派的角色："
            + "、".join(f"{role_label(role)}（{role}）" for role in pending)
            + "；要跑它们就单独派一次。"
        )
    return "\n".join(lines)


async def _auto_repair(
    session: Session,
    host: Any,
    coordinator: Any,
    plan: Any,
    campaign: Any,
    children: list[Session],
    dispatched: list[str],
    *,
    spec: Any,
    custom: str,
    written: Any,
    plans: Any,
    ledger: Any,
    bindings: Any,
) -> tuple[Any, list[Session], list[str]]:
    """没通过验收时按修复计划重派，最多两轮；走不通的部分交回主控。

    同一失败指纹第二次出现立即停：能力不足的任务重派只会再失败一次。
    """
    from vsagent.core.agent.execution import repair

    notes: list[str] = []
    state = session.task_state
    for _ in range(repair.MAX_ROUNDS):
        current = repair.plan_from_campaign(
            campaign, spec=spec, ledger=ledger, task_state=state
        )
        if current is None:
            break
        fresh = state.record_repair(current.to_dict())
        if fresh and not current.user_decisions:
            if ledger is not None:
                from vsagent.core.agent.state.ledger import LedgerError

                for handle in current.invalid_artifacts:
                    try:
                        ledger.invalidate(handle, current.reason, cascade=False)
                    except LedgerError as error:
                        notes.append(f"{handle} 没能标失效：{error}")
            state.invalidate_for_artifacts(
                [*current.invalid_artifacts, *current.stale_artifacts],
                current.reason or "上游产物失效",
            )
            session.touch()
        if current.user_decisions:
            current_blockers = list(state.blockers)
            fresh_notes = [
                f"待用户决定：{item}"
                for item in current.user_decisions
                if f"待用户决定：{item}" not in current_blockers
            ]
            if fresh_notes:
                state.apply(blockers=current_blockers + fresh_notes)
                session.touch()
        notes.append(f"第 {current.round} 轮：{current.summary()}")
        if not current.executable():
            break

        rerun_dispatched: list[str] = []
        started = host.start_campaign(
            session,
            coordinator.run(
                session,
                plan,
                spec,
                task=custom,
                constraints=written,
                roles=current.rerun_roles,
                role_plans=plans,
                on_dispatch=lambda task, child: rerun_dispatched.append(child.id),
                bindings=bindings,
            ),
            on_done=lambda done: _record_campaign(
                session, done, ledger, spec=spec, bindings=bindings
            ),
        )
        if not started:
            notes.append("修复重派没有启动：这个会话已经有一场在执行")
            break
        retry, error, cancelled = await host.wait_campaign(session.id)
        fresh = _campaign_children(session, host, rerun_dispatched)
        children.extend(fresh)
        if cancelled or error or retry is None:
            notes.append(f"修复重派没有正常结束：{error or '已中断'}")
            break
        dispatched.extend(rerun_dispatched)
        campaign = _merge_campaigns(campaign, retry)
    return campaign, children, notes


def _merge_campaigns(first: Any, second: Any) -> Any:
    """把一次修复重派并回原来的战役结果，按任务号覆盖旧结局。"""
    from vsagent.core.agent.execution.scheduler import Schedule
    from vsagent.core.agent.execution.coordinator import Campaign

    outcomes = dict(first.schedule.outcomes)
    outcomes.update(second.schedule.outcomes)
    reports = dict(first.schedule.reports)
    reports.update(second.schedule.reports)
    tasks = {task.task_id: task for task in first.tasks}
    tasks.update({task.task_id: task for task in second.tasks})
    pending = list(first.pending)
    pending.extend(role for role in second.pending if role not in pending)
    return Campaign(
        plan=first.plan,
        tasks=tuple(tasks.values()),
        schedule=Schedule(outcomes=outcomes, reports=reports),
        warnings=first.warnings,
        pending=tuple(pending),
    )


def _role_tokens(role: str) -> tuple[str, ...]:
    from vsagent.core.agent.roles.profiles import role_label

    return tuple(dict.fromkeys((role, role_label(role))))


def _kernel_done_line(text: str) -> bool:
    from vsagent.core.agent.roles import catalog

    return any(text == f"{token}：完成" for role in catalog.AGENTS for token in _role_tokens(role))


def _kernel_todo_line(text: str) -> bool:
    from vsagent.core.agent.roles import catalog

    if text.startswith("计划里还没派："):
        return True
    return any(
        text == f"{token}：没来得及跑"
        for role in catalog.AGENTS
        for token in _role_tokens(role)
    )


def _kernel_blocker_line(text: str) -> bool:
    from vsagent.core.agent.execution.coordinator import STATUS_WORDS
    from vsagent.core.agent.roles import catalog

    if text.startswith(("预检：", "验收：", "修复计划：", "待用户决定：")):
        return True
    words = (*STATUS_WORDS.values(), "完成")
    for role in catalog.AGENTS:
        for token in _role_tokens(role):
            if text in {f"{token}：{word}" for word in words}:
                return True
            if text.startswith(f"{token}：报告"):
                return True
    return False


def _merge_unique(*groups: Iterable[str]) -> list[str]:
    out: list[str] = []
    for group in groups:
        for item in group:
            text = str(item).strip()
            if text and text not in out:
                out.append(text)
    return out


def _record_campaign(
    session: Session,
    campaign: Any,
    ledger: SessionLedger | None = None,
    *,
    spec: Any = None,
    bindings: Any = None,
) -> None:
    """把这次执行的结果写进任务状态，并收掉上一场留下的内核进度。

    模型自己写的进度条目保留；内核按角色生成的完成、失败、预检、验收与修复
    条目按当前这一场重算，避免上一轮的阻塞在问题消失后继续挂在状态里。
    完成记录只收 `done`：`partial` 没通过验收，下一轮仍应留在活动角色里。
    """
    done, todo, blocked = campaign.progress()
    pending = [str(role) for role in getattr(campaign, "pending", ()) or ()]
    if pending:
        # 没派的角色要进待办：不然下一轮看任务状态，会以为整份计划都跑过了。
        todo = [*todo, f"计划里还没派：{'、'.join(pending)}（要跑就单独派一次）"]
    schedule = getattr(campaign, "schedule", None)
    tasks: dict[str, Any] = {}
    if schedule is not None:
        tasks = {task.task_id: task for task in campaign.tasks}
        for task_id, outcome in schedule.outcomes.items():
            task = tasks.get(task_id)
            report = getattr(schedule.reports.get(task_id), "report", None)
            if task is None or report is None or outcome.status == "done":
                continue
            detail = "；".join(
                str(item).strip()
                for item in (
                    *outcome.problems,
                    *report.limitations[:2],
                    *report.unresolved_questions[:2],
                )
                if str(item).strip()
            )
            line = f"{task.role}：报告{report.status}"
            if detail:
                line += f"；{detail}"
            if line not in blocked:
                blocked.append(line)
    state = session.task_state
    kept_done = [item for item in state.done if not _kernel_done_line(item)]
    kept_todo = [item for item in state.todo if not _kernel_todo_line(item)]
    kept_blocked = [
        item for item in state.blockers if not _kernel_blocker_line(item)
    ]
    state.apply(
        done=_merge_unique(kept_done, done),
        todo=_merge_unique(kept_todo, todo),
        blockers=_merge_unique(kept_blocked, blocked),
    )
    if schedule is not None and not campaign.unfinished() and not pending:
        state.reset_repair()

    if schedule is not None:
        fingerprints: dict[str, str] = {}
        if ledger is not None:
            ledger.reconcile()
            fingerprints = {
                str(entry.handle): entry.fingerprint
                for entry in ledger.entries()
                if entry.fingerprint
            }
        from vsagent.core.agent.execution.reports import report_root

        for task_id, outcome in schedule.outcomes.items():
            if outcome.status != "done":
                continue
            task = tasks.get(task_id)
            report = getattr(schedule.reports.get(task_id), "report", None)
            if task is None or report is None:
                continue
            path = (
                str(report_root() / session.id / f"{outcome.session_id}.md")
                if outcome.session_id
                else ""
            )
            record = _completion_record(
                task,
                report,
                fingerprints,
                schedule.reports,
                spec=spec,
                ledger=ledger,
                bindings=bindings,
                report_path=path,
            )
            if record is not None:
                state.record_completion(record)
    session.touch()


def _completion_record(
    task: Any,
    report: Any,
    fingerprints: dict[str, str],
    reports: dict[str, Any],
    *,
    spec: Any = None,
    ledger: Any = None,
    bindings: Any = None,
    report_path: str = "",
) -> dict[str, Any] | None:
    """把一份跑完的任务收成可复用的完成记录。

    `inputs` 同时带本角色自己的输入与直接上游的产物，`fingerprints` 只收登记表
    里认得的 handle。以后判断这条完成是否还能复用，先看这些编号还在不在。
    只转发当前可用的产物：跑的过程中被失效或替代的引用进 `stale_refs`。
    """
    role = str(getattr(task, "role", "") or "").strip()
    objective = str(getattr(task, "objective", "") or "").strip()
    if not role or not objective:
        return None
    raw_outputs = [
        str(item).strip()
        for item in getattr(report, "artifact_refs", ())
        if str(item).strip()
    ]
    outputs: list[str] = []
    stale_refs: list[str] = []
    table: dict[str, Any] = {}
    if ledger is not None:
        table = {str(entry.handle): entry for entry in ledger.entries(include_inactive=True)}
    for raw in raw_outputs:
        for token in str(raw).replace("，", "、").split("、"):
            key = token.strip()
            if not key:
                continue
            entry = table.get(key)
            if ledger is None or entry is None or (
                str(getattr(entry, "status", "active")) in ("active", "provisional")
                and str(getattr(entry, "file_state", "ok")) == "ok"
            ):
                if key not in outputs:
                    outputs.append(key)
            elif key not in stale_refs:
                stale_refs.append(key)
    inputs: dict[str, str] = {
        str(key): str(value)
        for key, value in dict(getattr(task, "input_refs", {}) or {}).items()
    }
    for dep in getattr(task, "dependencies", ()) or ():
        upstream = str(dep)
        built = reports.get(upstream)
        upstream_report = getattr(built, "report", None)
        if upstream_report is None:
            continue
        if upstream_report.artifact_refs:
            inputs[f"上游产物 {upstream}"] = "、".join(upstream_report.artifact_refs)
        if upstream_report.evidence_refs:
            inputs[f"上游证据 {upstream}"] = "、".join(upstream_report.evidence_refs[:5])

    known: dict[str, str] = {}
    for raw in [*outputs, *inputs.values()]:
        for token in str(raw).replace("，", "、").split("、"):
            key = token.strip()
            if key in fingerprints:
                known[key] = fingerprints[key]
    goals = [
        str(item).strip()
        for item in getattr(task, "goals", ()) or ()
        if str(item).strip()
    ] or [part.strip() for part in objective.split("；") if part.strip()]
    goal_id = ""
    for row in getattr(spec, "subgoals", ()) or ():
        if str(row.get("agent") or "").strip() != role:
            continue
        row_goal = str(row.get("goal") or "").strip()
        if row_goal and (row_goal in goals or row_goal == objective):
            goal_id = str(row.get("goal_id") or "").strip()
            if goal_id:
                break
    if not goal_id:
        from vsagent.core.agent.roles.contracts.task import stable_goal_id

        goal_id = stable_goal_id(role, goals[0] if goals else objective)
    from vsagent.core.agent.execution.reports import digest as report_digest

    summary = _cap_report(
        report_digest(report), limit=COMPLETION_SUMMARY_TOKENS
    )
    followups = [
        str(row.get("action") or "").strip()
        for row in getattr(report, "suggested_followups", ()) or ()
        if isinstance(row, dict) and str(row.get("action") or "").strip()
    ]
    return {
        "role": role,
        "goal_id": goal_id,
        "goals": goals or [objective],
        "objective": objective,
        "task_id": str(getattr(spec, "task_id", "") or ""),
        "revision": int(getattr(spec, "revision", 0) or 0),
        "outcome": "done",
        "required_outputs": [
            str(item).strip()
            for item in getattr(task, "required_outputs", ())
            if str(item).strip()
        ],
        "artifact_refs": list(outputs),
        "inputs": inputs,
        "input_bindings": bindings.as_dict() if hasattr(bindings, "as_dict") else {},
        "outputs": outputs,
        "stale_refs": stale_refs,
        "fingerprints": known,
        "report_path": report_path,
        "summary": summary,
        "limitations": [
            str(item).strip()
            for item in getattr(report, "limitations", ())[:COMPLETION_LIST_LIMIT]
            if str(item).strip()
        ],
        "unresolved_questions": [
            str(item).strip()
            for item in getattr(report, "unresolved_questions", ())[
                :COMPLETION_LIST_LIMIT
            ]
            if str(item).strip()
        ],
        "suggested_followups": followups[:COMPLETION_LIST_LIMIT],
        "report_status": str(getattr(report, "status", "") or "").strip(),
        "report_revision": int(getattr(spec, "revision", 0) or 0),
        "status": "done",
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# 一条完成记录里报告摘要的预算：四条合计一千二百 token，单条按 _cap_report 截断。
COMPLETION_SUMMARY_TOKENS = 300
COMPLETION_LIST_LIMIT = 5


# 一次报告里最多写几个子 agent、每个写多长。取小值：这份报告进的是父会话
# 的上下文；每个子 agent 的全文另写到 `runs/reports/` 下，索引里的路径
# 可以直接用 `read` 取。没列出的那些也有文件，不缺入口。
MAX_REPORTS = 8
REPORT_LIMIT = 800
# 一份报告整段进父会话上下文的上限（token）与字符上限。
#
# 单条的 800 字是「别把结论全文抄过来」；这个总数管的是「八个子 agent 一起报」：
# 摘要、报告路径与章节目录进去后，常见的一场仍要能留在同一条结果里而不被压缩。
# 字符上限与模型输出预算相同，超过时先丢后列条目，并保留去哪看全文的尾注。
REPORT_TOKENS = 2400


def _status_text(status: str) -> str:
    """状态的中文说法。与界面右栏用同一套词。"""
    return {
        "idle": "空闲",
        "running": "运行中",
        "done": "完成",
        "failed": "失败",
        "cancelled": "已中断",
    }.get(status, status)


def _last_result(session: Session) -> str:
    """子 agent 最后交回来的那一段正文。

    预览只留 800 字。全文的入口在报告开头那条索引里，这里不再重复写一遍
    路径：每行一句路径会把 1500 token 的预算吃掉一大块。
    """
    from vsagent.core.agent.execution.reports import answer_text

    text = answer_text(session)
    if len(text) > REPORT_LIMIT:
        text = text[:REPORT_LIMIT] + "…（预览已截断；结论与限制见摘要，完整原文按章节目录补读）"
    return text


def _output_files(session: Session) -> list[str]:
    """子 agent 会话里出现过的产出文件。

    只取路径，不读内容：报告进父会话的上下文，列文件就够了，
    细节进那个子 agent 的界面看。最多列 5 个，多了写「等 N 个」。
    """
    found: list[str] = []
    for message in session.messages:
        for part in message.parts:
            if part.type is PartType.FILE and part.file_path:
                path = part.file_path
            elif part.type is PartType.PATCH and part.text:
                path = part.text
            else:
                continue
            if path not in found:
                found.append(path)
    return found


def _inline_text(value: Any) -> str:
    return " ".join(str(value).split())


def _report_directory_line(path: str) -> str:
    from vsagent.core.agent.execution.reports import section_lines

    sections = section_lines(Path(path).read_text(encoding="utf-8"))
    if not sections:
        return ""
    parts = []
    for title, start, end in sections:
        span = f"{start}-{end}" if end > start else str(start)
        parts.append(f"{title} 第 {span} 行")
    return "章节目录：" + "；".join(parts)


def _report_lines(child: Session, built: Any = None) -> list[str]:
    """结构化派发的子 agent：补一段按角色判过的报告摘要。

    自由文本派发的子会话没有角色，这里什么都不加——它们的结论已经在上一行。
    不合格时不重写一份"看起来能做"的摘要，而是把缺什么直接写出来，
    父会话据此决定要不要让它补交。
    """
    if built is None:
        built = _built_report(child)
    if built is None:
        if not child.agent_role:
            return []
        return [f"  报告：角色 {child.agent_role} 不在说明书里，无法判"]
    if built.acceptable:
        head = f"  报告：合格（{child.agent_role}）"
    else:
        head = f"  报告：不合格（{child.agent_role}）—— " + "；".join(built.problems)
    lines = [head]
    report = built.report
    if report.artifact_refs:
        lines.append(f"  产物句柄：{'、'.join(report.artifact_refs[:5])}")
    if report.evidence_refs:
        lines.append(f"  证据：{'、'.join(report.evidence_refs[:3])}")
    limits = [
        _inline_text(item)
        for item in getattr(report, "limitations", ())[:3]
        if _inline_text(item)
    ]
    if limits:
        lines.append("  限制：" + "；".join(limits))
    pending = [
        _inline_text(item)
        for item in getattr(report, "unresolved_questions", ())[:3]
        if _inline_text(item)
    ]
    if pending:
        lines.append("  未决：" + "；".join(pending))
    from vsagent.core.agent.execution.reports import failed_calls

    failures = failed_calls(child, limit=3)
    if failures:
        lines.append(
            "  失败："
            + "；".join(
                f"{item['tool']}（{item['failure_kind']}）" for item in failures
            )
        )
    return lines


def _report_markdown(
    parent: Session, child: Session, built: Any = None
) -> str:
    """写进磁盘的那一份：交付正文全文，不受上下文预算限制。"""
    from vsagent.core.agent.execution.reports import answer_blocks, failed_calls

    header = [
        f"# {child.title or child.id}",
        "",
        f"会话：{child.id}",
        f"父会话：{parent.id}",
        f"角色：{child.agent_role or '自由文本'}",
        f"状态：{_status_text(child.status)}",
    ]
    if child.status_note:
        header.append(f"说明：{child.status_note}")
    sections: list[tuple[str, list[str]]] = []
    text = answer_blocks(child)
    sections.append(("结论", text.splitlines() if text else ["（还没有回复）"]))
    if child.agent_role and child.status in ("done", "failed", "cancelled"):
        report_lines = [line.strip() for line in _report_lines(child, built)]
        if report_lines:
            sections.append(("报告摘要", report_lines))
    failures = failed_calls(child)
    if failures:
        sections.append(
            (
                "失败的工具调用",
                [
                    f"- {item['tool']}（{item['failure_kind']}）：{item['reason']}"
                    for item in failures
                ],
            )
        )
    files = _output_files(child)
    if files:
        sections.append(("产出文件", [f"- {path}" for path in files]))
    directory: list[str] = []
    placements: list[tuple[str, list[str], int]] = []
    cursor = len(header) + len(sections) + 4
    for title, content in sections:
        end = cursor + len(content)
        span = f"{cursor}-{end}" if end > cursor else str(cursor)
        directory.append(f"- {title}：第 {span} 行")
        placements.append((title, content, cursor))
        cursor = end + 2
    lines = [*header, "", "## 目录", *directory]
    for title, content, _ in placements:
        lines.extend(["", f"## {title}", *content])
    return "\n".join(lines) + "\n"


def _report_index(
    parent: Session, children: Iterable[Session], paths: dict[str, str]
) -> str:
    """一场战役的索引：一行一个子 agent，指向它的全文。"""
    lines = [f"# {parent.title or parent.id} 的子 agent 报告", ""]
    for child in children:
        lines.append(
            f"- {child.title or child.id}（{child.id}，"
            f"{child.agent_role or '自由文本'}，{_status_text(child.status)}）"
            f"→ {paths.get(child.id, '（没有写成）')}"
        )
    return "\n".join(lines) + "\n"


def _cap_report(text: str, limit: int = REPORT_TOKENS, index: str = "") -> str:
    """把整份报告压到限额以内：**按行**丢，末尾写明去哪看全文。

    不按字符截：报告是「一行一个子 agent」的结构，切在半行上会留下半句结论，
    读的人分不清那一行说的是谁。全文在磁盘上，尾注给出 `read` 能用的路径。
    """
    if estimate_tokens(text) <= limit and len(text) <= MODEL_OUTPUT_LIMIT:
        return text
    if index:
        note = (
            f"\n（报告已截断；全文索引见 {index}，先看已列摘要与章节目录，"
            "只有核对具体数值、原文或引文时才按行号补读）"
        )
    else:
        note = "\n（报告已截断；先看已列摘要与章节目录，完整内容在各子 agent 的报告文件里）"
    kept: list[str] = []
    used = estimate_tokens(note)
    chars = len(note)
    for line in text.splitlines():
        cost = estimate_tokens(line) + 1
        if used + cost > limit or chars + len(line) + 1 > MODEL_OUTPUT_LIMIT:
            break
        kept.append(line)
        used += cost
        chars += len(line) + 1
    return "\n".join(kept) + note


def _report_evidence(child: Session, built: Any = None) -> list[dict]:
    """子会话报告里的证据对象，供父会话建立一场的证据池。

    与 `_report_lines` 用的是同一份报告；证据对象不塞进给模型看的那段文字，
    只放进工具结果的 `meta` 里，由循环层交给答案状态。
    """
    if built is None:
        built = _built_report(child)
    if built is None:
        return []
    # 只带父会话建立证据池需要的字段，正文截短：这份元数据会写进状态文件，
    # 一条证据的全文留在子会话的答案状态里。
    trimmed: list[dict] = []
    for item in built.report.evidence:
        trimmed.append(
            {
                "id": item.get("id", ""),
                "content": str(item.get("content") or "")[:400],
                "source": item.get("source", ""),
                "source_type": item.get("source_type", ""),
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "published_at": item.get("published_at", ""),
                "metadata": {
                    key: value
                    for key, value in (item.get("metadata") or {}).items()
                    if key in ("pmid", "doi", "ref", "handle")
                },
            }
        )
    return trimmed
