"""子 agent 的派发：把父会话的一段消息复制成一条独立会话，并交给它一个任务。

这个模块放两样东西：

- `fork_messages`：纯数据复制，不碰事件、不碰界面；
- `DispatchCampaignTool`：唯一的派发工具，把角色与非空工作说明交给执行，并等它结束。

真正「起一条后台任务」的是 `AgentHost`（`host.py`）。分开的理由和 `task.py`
一样：工具层不该知道怎么调度，调度层也不该知道模型的参数长什么样。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Iterable

from vsagent.core.models import Message, Part, PartType, Session
from vsagent.core.agent.roles import catalog
from vsagent.core.agent.roles.prompt import MODEL_OUTPUT_LIMIT, estimate_tokens, translate_message
from vsagent.core.agent.state.ledger import SessionLedger
from vsagent.core.agent.tools import Tool, ToolError, ToolResult, ToolSpec
from vsagent.core.agent.validators import inputs as input_checks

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

    `digest` 是父会话登记表当前可解析的引用索引（`SessionLedger.digest()`），**只在
    没复制历史时才给**，且只作定位，不代表文件可读取或共享状态可修改。
    工作目录、获准输入、交付位置与运行能力由统一动态环境生成器
    `environment_context.render_environment_for` 在运行时环境中渲染一次，
    本函数不再手写第二份工作目录或共享目录说明。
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
            lines.append(
                "父会话登记表当前可解析的引用（仅用于定位；"
                "文件能否读取、共享状态能否修改以本次任务授权为准）："
            )
            lines.append(digest.strip())
    if dropped:
        lines.append(f"其中更早的 {dropped} 条消息因上下文预算没有复制。")
    lines.extend(
        [
            "你不能再创建新的子 agent；需要拆分时把建议写进结论。",
            "完成后给出结论；有产物与来源就写清楚，没做到的部分如实说明。",
        ]
    )
    return "\n".join(lines)




_HOST_PATH_PATTERNS = (
    re.compile(r"(?:~|\$HOME|\$\{HOME\})/\.vsagent(?:/[^\s\"'，。；;]*)?", re.I),
    re.compile(r"(?:^|[\s（(\"'`])(?:/|~|[A-Za-z]:[\\/])[^\s\"'，。；;]*\.vsagent(?:/[^\s\"'，。；;]*)?", re.I),
    re.compile(r"(?:^|[\s（(\"'`])[^\s\"'，。；;]*workspaces/ses_[A-Za-z0-9_-]*", re.I),
    re.compile(r"(?:^|[\s（(\"'`])[^\s\"'，。；;]*runs/reports/ses_[A-Za-z0-9_-]*", re.I),
    re.compile(r"(?<![A-Za-z0-9_])(?:ses_[A-Za-z0-9]{3,}|task_[A-Za-z0-9]{4,})(?![A-Za-z0-9_])"),
)
_HOST_PATH_MESSAGE = (
    "跨任务工作区不可见，也不属于本任务输入。请使用已登记 artifact/输入句柄，"
    "或先用 register_product / register_artifact 登记，或由平台按授权复制为本次输入。"
)


def host_path_references(text: Any) -> list[str]:
    """找出自由文本里的宿主工作区/跨任务执行引用；跳过 URL 内的片段。"""
    if not isinstance(text, str) or not text.strip():
        return []
    value = text.strip()
    found: list[str] = []
    url_spans = [
        (m.start(), m.end())
        for m in re.finditer(r"https?://[^\s，。；;）)]+", value, re.I)
    ]
    for pattern in _HOST_PATH_PATTERNS:
        for match in pattern.finditer(value):
            token = match.group(0).strip().strip("（(\"'`")
            if not token or "://" in token or token in found:
                continue
            # URL 内的路径段不是宿主路径
            start = match.start()
            if any(left <= start < right for left, right in url_spans):
                continue
            found.append(token)
    return found


def reject_host_paths(*fields: Any) -> None:
    hits: list[str] = []
    for field in fields:
        if isinstance(field, (list, tuple)):
            for item in field:
                if isinstance(item, dict):
                    for value in item.values():
                        if isinstance(value, str):
                            for hit in host_path_references(value):
                                if hit not in hits:
                                    hits.append(hit)
                elif isinstance(item, str):
                    for hit in host_path_references(item):
                        if hit not in hits:
                            hits.append(hit)
        elif isinstance(field, str):
            for hit in host_path_references(field):
                if hit not in hits:
                    hits.append(hit)
    if hits:
        raise ToolError(
            _HOST_PATH_MESSAGE + "（检测到：" + "、".join(hits[:4]) + "）"
        )


class DispatchCampaignTool(Tool):
    """把一段工作委派给一个专业角色，并等到它结束。

    轻量入口只接收角色、工作说明、显式输入与交付要求。角色是否存在、当前主体
    能否派发、输入句柄是否可用，都由下面在执行前核验；不构造任务规格或计划。
    """

    spec = ToolSpec(
        name="dispatch_campaign",
        description=(
            "将一个明确的问题委派给获准的专业助手。选定助手并说明任务、用户限制和需要解决的问题，"
            "按需附上可用输入与期望产物。根据实际返回的状态、证据和局限判断下一步。"
            "恢复工作前先查看已有进展，避免重复执行。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "enum": list(catalog.AGENTS),
                    "description": "专业角色名",
                },
                "task": {
                    "type": "string",
                    "description": "非空自然语言工作说明",
                },
                "inputs": {
                    "description": (
                        "输入槽位：每项含 slot（用途）、ref（仅纯句柄，如 receptor#6）、"
                        "description（说明）、assets（受控逻辑资源名，如 source）、required（是否必需）；"
                        "也接受槽位到纯句柄的对象映射。带说明或路径的机器字段会被拒绝。"
                    ),
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "slot": {"type": "string", "description": "用途"},
                            "ref": {"type": "string", "description": "纯登记句柄"},
                            "description": {"type": "string", "description": "说明"},
                            "assets": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "受控逻辑资源名",
                            },
                            "required": {"type": "boolean", "description": "是否必需"},
                        },
                        "required": ["slot", "ref"],
                        "additionalProperties": False,
                    },
                },
                "requested_outputs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "交付要求；正式交付物名取自能力目录，已登记句柄（如 receptor#1）按必须返回的产物核对，其他文字作为期望说明写入约束；留空为纯文字咨询",
                },
            },
            "required": ["agent", "task"],
            "additionalProperties": False,
        },
    )

    session_argument = "session"
    spawn_argument = "spawner"
    context_argument = "ledger"
    invocation_argument = "invocation"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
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
        return await _light_delegation(arguments, session, host, ledger)


def _light_inputs(raw: Any) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    declared = input_checks.parse_declared_inputs(raw)
    if declared.issues:
        raise ToolError(
            "输入引用无效（invalid_ref）：" + input_checks.issue_message(declared.issues)
        )
    refs = {spec.slot: spec.ref for spec in declared.specs}
    metadata = {spec.slot: spec.fields() for spec in declared.specs}
    return refs, metadata


def _light_outputs(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ToolError("requested_outputs 应当是字符串数组。")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ToolError("requested_outputs 里每项必须是非空字符串。")
        text = item.strip()
        if text not in out:
            out.append(text)
    return tuple(out)


def _light_parent_task_id(session: Session) -> str:
    """父任务号只从已登记的运行记录取；根会话没有运行号时留空。"""
    return str(getattr(session, "task_id", "") or "")


async def _light_delegation(
    arguments: dict[str, Any],
    session: Session,
    host: Any,
    ledger: SessionLedger,
) -> ToolResult:
    from vsagent.core.agent.execution.coordinator import Coordinator
    from vsagent.core.agent.execution.dispatcher import AgentDispatcher
    from vsagent.core.agent.execution.projection import (
        Delegation,
        classify_requested_outputs,
        expectation_constraints,
        logical_task_id,
        task_fingerprint,
        task_fingerprint_for,
    )
    from vsagent.core.agent.execution.reports import digest, prepare_report_dir
    from vsagent.core.agent.execution.scheduler import AgentScheduler
    from vsagent.core.agent.roles.profiles import profile, role_label

    raw_role = arguments.get("agent")
    if not isinstance(raw_role, str) or not raw_role.strip():
        raise ToolError("委派缺少角色：agent 必须是专业角色名。")
    role = raw_role.strip()
    if role == "principal":
        raise ToolError("主控不向自己派发：它负责拆解与汇总。")
    if role not in catalog.AGENTS:
        raise ToolError(f"没有这个角色：{role}。可用：{'、'.join(catalog.AGENTS)}")
    raw_task = arguments.get("task")
    if not isinstance(raw_task, str) or not raw_task.strip():
        raise ToolError("委派缺少任务：task 必须是非空自然语言说明。")
    objective = raw_task.strip()
    invocation = str(arguments.get("invocation") or "").strip()
    if not invocation:
        return ToolResult(
            output="内核装配问题：这次派发没有拿到调用标识，不能安全地判断是否已经执行。",
            failed=True,
        )

    declared = input_checks.parse_declared_inputs(arguments.get("inputs"))
    if declared.issues:
        raise ToolError(
            "输入引用无效（invalid_ref）：" + input_checks.issue_message(declared.issues)
        )
    input_refs = {spec.slot: spec.ref for spec in declared.specs}
    input_specs = {spec.slot: spec.fields() for spec in declared.specs}
    bad = input_checks.validate_specs(declared.specs, ledger)
    fatal = tuple(
        issue for issue in bad if issue.code != input_checks.MISSING_ASSET
    )
    if fatal:
        raise ToolError("输入引用不可用：" + input_checks.issue_message(fatal))
    outputs = _light_outputs(arguments.get("requested_outputs"))
    # 用户写在父会话任务状态里的要求随这次委派生效。
    constraints = tuple(
        str(item).strip()
        for item in (getattr(session.task_state, "constraints", ()) or ())
        if str(item).strip()
    )
    reject_host_paths(
        objective,
        input_specs,
        outputs,
        constraints,
    )
    try:
        outputs, expectations = classify_requested_outputs(role, outputs)
    except ValueError as error:
        raise ToolError(str(error)) from error
    constraints = expectation_constraints(constraints, expectations)
    from vsagent.core.agent.execution import workspace as workspace_module
    from vsagent.core.agent.execution.projection import environment_fingerprint

    plans = workspace_module.plan_specs(declared.specs, ledger)
    blocking = [
        plan for plan in plans
        if plan.required and plan.state not in (
            input_checks.READY, input_checks.METADATA_ONLY,
        )
    ]
    available_required = [
        plan for plan in plans
        if plan.required and plan.state in (
            input_checks.READY, input_checks.METADATA_ONLY,
        )
    ]
    fingerprint = task_fingerprint(
        role,
        objective,
        input_refs=input_refs,
        input_specs=input_specs,
        required_outputs=outputs,
        constraints=constraints,
        goals=(objective,),
        environment=environment_fingerprint(),
    )
    logical = logical_task_id(role, fingerprint)
    try:
        task = Delegation(
            role=role,
            objective=objective,
            input_refs=input_refs,
            input_specs=input_specs,
            required_outputs=outputs,
            constraints=constraints,
            parent_task_id=_light_parent_task_id(session),
            fingerprint=fingerprint,
        ).build(invocation_id=invocation, session_id=session.id)
    except ValueError as error:
        raise ToolError(str(error)) from error
    from vsagent.core.agent.execution.dependency import role_gaps

    gaps = role_gaps(
        role,
        input_refs=input_refs,
        ledger=ledger,
    )
    if (blocking and not available_required) or gaps:
        issues_block = tuple(
            input_checks.InputIssue(
                plan.slot, plan.ref, plan.state, plan.reason,
                plan.required, asset=plan.asset,
            )
            for plan in blocking
        ) + tuple(
            input_checks.InputIssue(
                gap.key, "", input_checks.MISSING_ASSET, gap.reason, True,
            )
            for gap in gaps
        )
        change = input_checks.required_change(issues_block)
        message = input_checks.blocked_message(
            affected_goal=objective,
            issues=issues_block,
            completed_scope=(),
            required_change_text=change,
        )
        unresolved = [
            {
                "slot": issue.slot,
                "reason": issue.code,
                "required_for": [objective],
            }
            for issue in issues_block
        ]
        return ToolResult(
            output=message,
            failed=True,
            meta={
                "delegation": "light",
                "agent": role,
                "logical_task_id": logical,
                "task_id": task.task_id,
                "invocation_id": task.invocation_id,
                "status": "blocked",
                "reused": False,
                "cancelled": False,
                "returned_refs": [],
                "unresolved": unresolved,
                "manifest_revision": 0,
                "next_action": change,
                "blocked_reason": message,
                "failed": True,
            },
        )
    current_fingerprint = task_fingerprint_for(
        task,
        input_versions=input_checks.versions(task.input_refs.values(), ledger),
        environment=environment_fingerprint(),
    )

    dispatcher = AgentDispatcher(host)
    existing = dispatcher.find(session, task.task_id)
    if existing is not None:
        if existing.status == "running":
            return await _existing_delegation(
                session,
                host,
                ledger,
                task,
                existing,
                role=role,
                logical=logical,
                verbose=digest,
                role_label=role_label,
                profile=profile,
            )
        if existing.input_fingerprint != current_fingerprint:
            return _input_changed_result(role, logical, task, existing, role_label)
        return await _existing_delegation(
            session,
            host,
            ledger,
            task,
            existing,
            role=role,
            logical=logical,
            verbose=digest,
            role_label=role_label,
            profile=profile,
        )

    if existing is None:
        for candidate in host.children_of(session.id):
            if (
                candidate.logical_task_id != logical
                or candidate.input_fingerprint != current_fingerprint
                or candidate.status in ("running", "cancelled")
            ):
                continue
            if _is_blocked_child(candidate, ledger):
                return await _existing_delegation(
                    session,
                    host,
                    ledger,
                    task,
                    candidate,
                    role=role,
                    logical=logical,
                    verbose=digest,
                    role_label=role_label,
                    profile=profile,
                )

    if host.campaign_running(session.id):
        raise ToolError("这个会话已经有一场执行在跑：等它结束，不要重复发起。")
    prepare_report_dir(session)
    before = {child.id for child in host.children_of(session.id)}
    dispatched: list[str] = []
    coordinator = Coordinator(AgentScheduler(dispatcher))
    started = host.start_campaign(
        session,
        coordinator.run(
            session,
            [task],
            on_dispatch=lambda _task, child: dispatched.append(child.id),
            reuse_completed=True,
            ledger=ledger,
        ),
        on_done=None,
    )
    if not started:
        raise ToolError("启动失败：这个会话已经有一场执行在跑。")
    campaign, error, cancelled = await _wait_campaign_tracked(host, session)
    children = _campaign_children(session, host, dispatched)
    reused = bool(children) and all(child.id in before for child in children)
    return _delegation_result(
        session,
        ledger,
        task,
        children,
        campaign=campaign,
        error=error,
        cancelled=cancelled,
        reused=reused,
        role=role,
        logical=logical,
        role_label=role_label,
        digest=digest,
    )




def _wait_publish(host: Any, session: Session) -> None:
    """把等待状态落盘并向界面发一条可读事件。"""
    autosave = getattr(host, "_request_autosave", None)
    if callable(autosave):
        autosave(session.id)
    bus = getattr(host, "bus", None)
    if bus is not None:
        try:
            bus.publish("wait.state", {"session_id": session.id, **dict(session.wait_state)})
        except Exception:
            pass


def _session_steps(session: Session | None) -> int:
    if session is None:
        return 0
    return sum(
        1
        for message in session.messages
        for part in message.parts
        if part.type is PartType.STEP_START
    )


async def _wait_campaign_tracked(host: Any, session: Session) -> tuple[Any, str, bool]:
    """等待战役结束，期间持久化父会话 wait_state 并定期刷新心跳。"""
    started = time.time()
    session.wait_state = {
        "status": "waiting",
        "campaign_id": str(getattr(session, "campaign_id", "") or ""),
        "session_ids": [],
        "current_session_id": "",
        "step": 0,
        "started_at": started,
        "last_activity_at": started,
    }
    _wait_publish(host, session)

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                children = list(host.children_of(session.id))
            except Exception:
                children = []
            active = []
            for child in children:
                try:
                    if str(child.status) == "running" or host.is_running(child.id):
                        active.append(child)
                except Exception:
                    pass
            current = active[-1] if active else (children[-1] if children else None)
            state = dict(getattr(session, "wait_state", {}) or {})
            state.update(
                {
                    "status": "waiting",
                    "session_ids": [child.id for child in children],
                    "current_session_id": current.id if current is not None else "",
                    "step": _session_steps(current),
                    "last_activity_at": time.time(),
                }
            )
            state.setdefault("started_at", started)
            session.wait_state = state
            session.touch()
            _wait_publish(host, session)

    beat = asyncio.create_task(heartbeat())

    def settle(status: str, reason: str = "") -> None:
        state = dict(getattr(session, "wait_state", {}) or {})
        state["status"] = status
        state["ended_at"] = time.time()
        if reason:
            state["reason"] = reason
        session.wait_state = state
        session.touch()
        _wait_publish(host, session)

    try:
        campaign, error, cancelled = await host.wait_campaign(session.id)
    except BaseException:
        settle("interrupted", "wait_cancelled")
        raise
    finally:
        beat.cancel()
    if cancelled:
        settle("interrupted", "cancelled")
    elif error:
        settle("failed", str(error)[:240])
    else:
        settle("done")
    return campaign, error, cancelled


def _is_blocked_child(child: Session, ledger: Any) -> bool:
    """判断已有子会话是否是同一条件下的受阻结果。"""
    if str(getattr(child, "task_status", "")) == "blocked":
        return True
    declaration = getattr(child, "finish_declaration", None)
    if isinstance(declaration, dict) and str(declaration.get("status") or "") == "blocked":
        return True
    built = _built_report(child, ledger)
    return built is not None and str(built.report.task_status) == "blocked"


def _input_changed_result(
    role: str,
    logical: str,
    task: Any,
    existing: Session,
    role_label: Any,
) -> ToolResult:
    """同一调用遇到输入版本变化时拒绝复用旧结果。"""
    return ToolResult(
        output=(
            f"{role_label(role)}（{role}）的这次运行 {existing.task_id or existing.id} "
            "依赖的输入版本或任务要求已经变化，旧结果不能复用；没有重新执行。"
            "请按当前输入和新的调用标识发起委派。"
        ),
        failed=True,
        meta={
            "delegation": "light",
            "agent": role,
            "logical_task_id": logical,
            "task_id": existing.task_id,
            "invocation_id": task.invocation_id,
            "status": "input_changed",
            "reused": False,
            "cancelled": False,
            "returned_refs": [],
            "failed": True,
        },
    )


async def _existing_delegation(
    session: Session,
    host: Any,
    ledger: SessionLedger,
    task: Any,
    existing: Session,
    *,
    role: str,
    logical: str,
    verbose: Any,
    role_label: Any,
    profile: Any,
) -> ToolResult:
    """同一调用恢复：复用已登记的那一次执行，绝不自动补发。"""
    if host.is_running(existing.id):
        minutes = profile(role).timeout_minutes or 30
        await host.wait([existing.id], timeout=max(1.0, float(minutes)) * 60)
    if existing.status == "running" or host.is_running(existing.id):
        return ToolResult(
            output=(
                f"{role_label(role)}（{role}）的这次执行仍在进行，运行 "
                f"{existing.task_id or existing.id}；没有重复启动。"
                "稍后用同一个调用恢复即可取回结果。"
            ),
            failed=True,
            meta={
                "delegation": "light",
                "agent": role,
                "logical_task_id": logical,
                "task_id": existing.task_id,
                "invocation_id": task.invocation_id,
                "status": "running",
                "reused": True,
                "uncertain": False,
            },
        )
    if existing.status not in ("done", "failed", "cancelled"):
        return ToolResult(
            output=(
                f"{role_label(role)}（{role}）的这次执行停在 {existing.status or '未知'}，"
                f"运行 {existing.task_id or existing.id}。无法确认它是否已经执行过，"
                "没有自动补发；请让用户确认后再发一次新的委派。"
            ),
            failed=True,
            meta={
                "delegation": "light",
                "agent": role,
                "logical_task_id": logical,
                "task_id": existing.task_id,
                "invocation_id": task.invocation_id,
                "status": "uncertain",
                "reused": True,
                "uncertain": True,
            },
        )
    return _delegation_result(
        session,
        ledger,
        task,
        [existing],
        campaign=None,
        error="",
        cancelled=existing.status == "cancelled",
        reused=True,
        role=role,
        logical=logical,
        role_label=role_label,
        digest=verbose,
    )


def _delegation_result(
    session: Session,
    ledger: SessionLedger,
    task: Any,
    children: Iterable[Session],
    *,
    campaign: Any,
    error: str,
    cancelled: bool,
    reused: bool,
    role: str,
    logical: str,
    role_label: Any,
    digest: Any,
) -> ToolResult:
    """把一次调用的执行记录收成工具结果；不新建子会话、不改任务编号。"""
    items = list(children)
    # 调度器结算时已经建过报告：摘要、归档与父级结果共用这一份，不重复判。
    schedule = getattr(campaign, "schedule", None) if campaign is not None else None
    shared: dict[str, Any] = {}
    for key, item in (getattr(schedule, "reports", {}) or {}).items() if schedule is not None else ():
        shared[str(key)] = item
        session_id = str(getattr(getattr(item, "report", None), "session_id", "") or "")
        if session_id:
            shared[session_id] = item
    paths, built, index = _write_reports(
        session,
        items,
        task.campaign_id or task.task_id,
        ledger=ledger,
        shared=shared,
    )
    outcomes = _dispatch_outcomes(campaign, items, built)
    first = items[0] if items else None
    run_id = first.task_id if first is not None else task.task_id
    if campaign is not None and outcomes:
        status = str(outcomes[0].get("status") or "")
    elif cancelled:
        status = "cancelled"
    elif error:
        status = "failed"
    elif first is not None and built.get(first.id) is not None:
        # 恢复已有运行时没有调度结果：报告里的任务状态就是这次返回的状态。
        status = built[first.id].report.task_status
    else:
        status = "completed"
    if first is not None and status == "completed" and campaign is None:
        report = built.get(first.id)
        if report is not None and not getattr(report, "acceptable", False):
            status = "partial"
    if not items:
        # 一个子会话都没建出来：不是完成，交给父会话按受阻处理。
        status = "blocked"
    if first is not None and first.status == "cancelled":
        cancelled = True
        status = "cancelled"
    report_ref = first.report_ref if first is not None else ""
    returned_refs: list[str] = []
    child_by_session = {child.id: child for child in items}
    for row in outcomes:
        child = child_by_session.get(str(row.get("session_id") or ""))
        if child is None:
            continue
        row["logical_task_id"] = child.logical_task_id or child.task_id
        row["parent_task_id"] = child.parent_task_id
        row["task_attempt"] = child.task_attempt
        row["report_ref"] = child.report_ref
        row["returned_refs"] = list(child.returned_refs)
        for ref in child.returned_refs:
            if ref not in returned_refs:
                returned_refs.append(ref)
    requested_handles: list[str] = []
    for token in input_checks.strict_handles(getattr(task, "required_outputs", ()) or ()):
        if token not in requested_handles:
            requested_handles.append(token)
    missing_requested: list[str] = []
    missing_reasons: list[str] = []
    if requested_handles:
        unusable = dict(input_checks.unusable(requested_handles, ledger))
        for handle in requested_handles:
            reason = unusable.get(handle)
            if reason is None and handle not in returned_refs:
                reason = "子任务没有返回这个产物"
            if reason is not None:
                missing_requested.append(handle)
                missing_reasons.append(f"{handle}（{reason}）")
        if missing_requested and status == "completed":
            status = "partial"

    lines: list[str] = []
    suffix = "（复用已有运行，未重复启动）" if reused else ""
    if not items:
        reasons = [
            str(item)
            for row in outcomes
            for item in (row.get("problems") or ())
            if str(item)
        ]
        if error:
            reasons.insert(0, error)
        lines.append(
            f"委派没有产生子会话：{role_label(role)}（{role}），"
            f"逻辑任务 {logical}{suffix}。"
            + (f"原因：{'；'.join(reasons)}" if reasons else "")
        )
    elif cancelled:
        lines.append(
            f"已中断：{role_label(role)}（{role}），逻辑任务 {logical}，"
            f"运行 {run_id}；没有把它当作完成{suffix}。"
        )
    elif error:
        lines.append(
            f"委派没有正常结束：{role_label(role)}（{role}），逻辑任务 {logical}，"
            f"运行 {run_id}；{error}{suffix}"
        )
    else:
        lines.append(
            f"已结束：{role_label(role)}（{role}），逻辑任务 {logical}，"
            f"运行 {run_id}，状态 {status}{suffix}"
        )
    if report_ref:
        lines.append(f"报告：{report_ref}")
    if index:
        lines.append(f"全文索引：{index}")
    if returned_refs:
        lines.append("返回引用：" + "、".join(returned_refs))
    if missing_requested:
        lines.append("未交付要求的产物：" + "；".join(missing_reasons))
    for child in items:
        item = built.get(child.id)
        if item is not None:
            # 缺产物也把正式回答、证据与缺口带回去：父会话要判断还能不能用。
            lines.append(digest(item.report))
    body = _cap_report("\n".join(lines), index=index)
    from vsagent.core.agent.roles.prompt import return_prompt

    guidance = return_prompt(status)
    if guidance:
        body = f"{body}\n\n{guidance}"
    failed = bool(cancelled or error or status != "completed")
    meta = {
        "delegation": "light",
        "agent": role,
        "logical_task_id": logical,
        "task_id": run_id,
        "invocation_id": task.invocation_id,
        "parent_task_id": task.parent_task_id,
        "status": status,
        "reused": reused,
        "cancelled": bool(cancelled),
        "returned_refs": returned_refs,
        "requested_outputs": list(getattr(task, "required_outputs", ()) or ()),
        "missing_requested_outputs": missing_requested,
        "report_ref": report_ref,
        "outcomes": outcomes,
        "failed": failed,
    }
    return ToolResult(output=body, failed=failed, meta=meta)


def _campaign_children(
    session: Session, host: Any, dispatched: Iterable[str]
) -> list[Session]:
    """这一场真正派出的子会话，按创建时间排序。

    按派发时记下的会话号取。同一调用重放时旧子会话也带着相同运行号，
    按它们筛选会把上一轮的会话一起收进这一场的报告里。
    """
    wanted = set(dispatched)
    children = [
        child for child in host.children_of(session.id) if child.id in wanted
    ]
    children.sort(key=lambda item: item.created_at)
    return children


def _dispatch_outcomes(
    campaign: Any,
    children: Iterable[Session],
    built: dict[str, Any] | None = None,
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
                target = advisories if outcome.status == "completed" else problems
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
        item = (built or {}).get(child.id)
        if item is not None:
            status = str(item.report.task_status or "blocked")
        else:
            status = {
                "done": "completed",
                "failed": "failed",
                "cancelled": "cancelled",
            }.get(str(child.status or ""), "blocked")
        problems = [child.status_note] if child.status_note else []
        if status in ("failed", "blocked") and not problems:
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


def _built_report(child: Session, ledger: Any = None) -> Any:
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
        child,
        spec,
        task_id=child.task_id,
        campaign_id=child.campaign_id,
        ledger=ledger,
    )


def _write_reports(
    session: Session,
    children: Iterable[Session],
    key: str,
    *,
    ledger: Any = None,
    shared: dict[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, Any], str]:
    """每个子会话写一份完整报告，再写这一场的索引。

    返回（子会话 id 到路径, 子会话 id 到报告, 索引路径）。报告只建一次：
    列表、证据与磁盘那一份用的是同一个判定结果。
    """
    from vsagent.core.agent.execution.reports import (
        returned_refs_for,
        save_index,
        save_report,
    )

    paths: dict[str, str] = {}
    built: dict[str, Any] = {}
    for child in children:
        report = None
        if shared:
            report = shared.get(child.task_id) or shared.get(child.id)
        if report is None:
            report = _built_report(child, ledger)
        built[child.id] = report
        if ledger is not None:
            child.returned_refs = returned_refs_for(child, report, ledger)
            if report is not None:
                report.report.produced_refs = tuple(child.returned_refs)
        saved = str(getattr(child, "report_ref", "") or "")
        if saved and Path(saved).is_file():
            # 同一调用恢复时复用同一份报告，不再另写一份。
            paths[child.id] = saved
            continue
        paths[child.id] = save_report(
            session,
            child,
            _report_markdown(session, child, report),
            ledger=ledger,
            built=report,
        )
    index = save_index(session, _report_index(session, children, paths), key)
    return paths, built, index


# 一次报告里最多写几个子 agent、每个写多长。取小值：这份报告进的是父会话
# 的上下文；每个子 agent 的全文另写到报告目录下，索引里的路径可以直接读取。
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
    lines.append(f"  交付：任务 {report.task_status}，运行 {report.execution_status}")
    if report.produced_refs:
        lines.append(f"  产物句柄：{'、'.join(report.produced_refs[:5])}")
    urls = [
        str(item.get("url") or "").strip()
        for item in report.evidence
        if str(item.get("url") or "").strip()
    ]
    if urls:
        lines.append(f"  证据：{'、'.join(urls[:3])}")
    if report.blocked_reason:
        lines.append(f"  阻塞：{_inline_text(report.blocked_reason)}")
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
    from vsagent.core.agent.execution.reports import answer, failed_calls

    report = getattr(built, "report", None)
    header = [
        f"# {child.title or child.id}",
        "",
        f"会话：{child.id}",
        f"父会话：{parent.id}",
        f"角色：{child.agent_role or '自由文本'}",
        f"状态：{_status_text(child.status)}",
    ]
    if report is not None:
        header.append(f"任务状态：{report.task_status}")
        header.append(f"运行状态：{report.execution_status}")
    if child.parent_task_id:
        header.append(f"父任务：{child.parent_task_id}")
    if child.logical_task_id:
        header.append(f"逻辑任务：{child.logical_task_id}")
    if child.task_id:
        header.append(
            f"运行编号：{child.task_id}（第 {child.task_attempt or 1} 次尝试）"
        )
    if child.status_note:
        header.append(f"说明：{child.status_note}")
    sections: list[tuple[str, list[str]]] = []
    text = answer(child).text
    sections.append(("正式回答", text.splitlines() if text else ["（本轮没有正式回答）"]))
    if child.agent_role and child.status in ("done", "failed", "cancelled"):
        report_lines = [line.strip() for line in _report_lines(child, built)]
        if report_lines:
            sections.append(("报告摘要", report_lines))
    if report is not None and report.unresolved_questions:
        sections.append(
            ("未完成", [f"- {_inline_text(item)}" for item in report.unresolved_questions])
        )
    if child.returned_refs:
        sections.append(("返回引用", [f"- {ref}" for ref in child.returned_refs]))
    failures = failed_calls(child)
    if failures:
        sections.append(
            (
                "失败的工具调用",
                [
                    f"- {item['tool']}（{item['failure_kind']}）"
                    f"{'（已恢复）' if item.get('resolved') else ''}：{item['reason']}"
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
