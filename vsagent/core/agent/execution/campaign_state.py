"""战役状态机：一件事走到哪一步，以及哪一步能跳到哪一步。

这里记录**这件事**走到哪一步（理解、规格、规划、派发、研究、汇总…），
具体计算流程由当前任务与显式领域入口决定。

三条取舍：

- **状态是"当前是什么"，不是"发生了一次变化"。** 重复写同一个状态不算错，
  直接返回；只有真的跳不过去时才抛。否则每轮都写一次的地方要各自判重。
- **终态之后开新一轮，不再校验。** 交付、取消、失败是这一轮的结束，不是这个
  会话的结束；下一轮从「研究」重新开始是正常的。终态之间互跳仍然拒绝——
  「已交付」变成「失败」没有意义。
- **卡住可以回到任何非终态。** 阻塞说的是这一步做不下去，不是这件事结束；
  解除之后回到哪一步由调用方决定，状态机不记历史。

派发、研究、汇总、取消、失败由 host 与派发工具推进；理解、澄清、规格、规划、
复核、交付、重规划由主 Agent 按当前入口显式推进——它们是人的判断，不该由代码替它宣布。
"""

from __future__ import annotations

from dataclasses import dataclass

UNDERSTANDING = "understanding"
CLARIFICATION = "clarification"
SPECIFICATION = "specification"
PLANNING = "planning"
DELEGATING = "delegating"
RESEARCH = "research"
INTEGRATION = "integration"
CRITICAL_REVIEW = "critical_review"
DELIVERY = "delivery"
REPLANNING = "replanning"
BLOCKED = "blocked"
CANCELLED = "cancelled"
FAILED = "failed"

STATES: tuple[str, ...] = (
    UNDERSTANDING,
    CLARIFICATION,
    SPECIFICATION,
    PLANNING,
    DELEGATING,
    RESEARCH,
    INTEGRATION,
    CRITICAL_REVIEW,
    DELIVERY,
    REPLANNING,
    BLOCKED,
    CANCELLED,
    FAILED,
)

STATE_LABELS: dict[str, str] = {
    UNDERSTANDING: "理解需求",
    CLARIFICATION: "澄清",
    SPECIFICATION: "定规格",
    PLANNING: "排计划",
    DELEGATING: "派发",
    RESEARCH: "研究进行中",
    INTEGRATION: "汇总结果",
    CRITICAL_REVIEW: "复核",
    DELIVERY: "已交付",
    REPLANNING: "重新规划",
    BLOCKED: "卡住",
    CANCELLED: "已取消",
    FAILED: "失败",
}

TERMINAL: frozenset[str] = frozenset({DELIVERY, CANCELLED, FAILED})

# 主链路。只写"往前走"的边，往后的横切边（卡住/取消/失败）由下面统一补。
_FORWARD: dict[str, tuple[str, ...]] = {
    UNDERSTANDING: (CLARIFICATION, SPECIFICATION),
    CLARIFICATION: (SPECIFICATION,),
    SPECIFICATION: (PLANNING,),
    PLANNING: (DELEGATING,),
    DELEGATING: (RESEARCH,),
    RESEARCH: (INTEGRATION,),
    INTEGRATION: (CRITICAL_REVIEW,),
    CRITICAL_REVIEW: (DELIVERY, REPLANNING),
    REPLANNING: (DELEGATING,),
}

_RESUMABLE: frozenset[str] = frozenset(_FORWARD)

ALLOWED: dict[str, frozenset[str]] = {
    state: frozenset(targets) | frozenset({BLOCKED, CANCELLED, FAILED})
    for state, targets in _FORWARD.items()
}
# 汇总之后可以直接补一轮研究：用户看了结果说「再查一个」，不必先走完交付。
# 这条边不进主链路——它不是一个必经步骤，而是一个允许的回头。
ALLOWED[INTEGRATION] = ALLOWED[INTEGRATION] | frozenset({RESEARCH})
ALLOWED[BLOCKED] = _RESUMABLE | frozenset({CANCELLED, FAILED})
ALLOWED[DELIVERY] = frozenset()
ALLOWED[CANCELLED] = frozenset()
ALLOWED[FAILED] = frozenset()


class CampaignStateError(ValueError):
    """跳不过去。消息里带两头的名字与能去的几格，调用方不必自己拼。"""


def label(state: str) -> str:
    """中文名。认不出的原样返回：一个没登记的状态不该让展示整段失败。"""
    return STATE_LABELS.get(state, state)


def is_terminal(state: str) -> bool:
    return state in TERMINAL


def why_not(current: str, target: str) -> str:
    """不能跳的理由；能跳时返回空串。`can` 与 `advance` 共用这一份判断。"""
    if target not in STATES:
        return f"不认识的状态「{target}」"
    if not current:
        if target in TERMINAL:
            return f"还没开始就到「{label(target)}」：第一格必须是进行中的状态"
        return ""
    if current not in STATES:
        return f"当前状态「{current}」没有登记，先把它改回一个已知状态"
    if current == target:
        return ""
    if current in TERMINAL:
        if target in TERMINAL:
            return f"「{label(current)}」与「{label(target)}」都是终态，不能互跳"
        # 终态之后是新的一轮：前面那些步骤上一轮已经走过。
        return ""
    if target not in ALLOWED[current]:
        reachable = "、".join(label(item) for item in sorted(ALLOWED[current]))
        return f"从「{label(current)}」不能直接到「{label(target)}」；这一步只能去：{reachable}"
    return ""


def can(current: str, target: str) -> bool:
    return not why_not(current, target)


def advance(current: str, target: str) -> str:
    """推进到目标状态并返回它。跳不过去时抛 `CampaignStateError`。"""
    reason = why_not(current, target)
    if reason:
        raise CampaignStateError(reason)
    return target


def soft_advance(current: str, target: str) -> tuple[str, str]:
    """推进；跳不过去时原样返回当前状态与理由。

    给「记账不该拦住流程」的调用方：状态机是记录，不是闸门。跳不过去说明
    调用点写错了，理由由调用方记进事件或返回给模型。
    """
    reason = why_not(current, target)
    if reason:
        return current, reason
    return target, ""


EXECUTION_FINISHED = "finished"
EXECUTION_FAILED = "failed"
EXECUTION_CANCELLED = "cancelled"
EXECUTION_INTERRUPTED = "interrupted"
EXECUTION_STATUSES: tuple[str, ...] = (
    EXECUTION_FINISHED,
    EXECUTION_FAILED,
    EXECUTION_CANCELLED,
    EXECUTION_INTERRUPTED,
)

TASK_COMPLETED = "completed"
TASK_PARTIAL = "partial"
TASK_BLOCKED = "blocked"
TASK_FAILED = "failed"
TASK_CANCELLED = "cancelled"
TASK_STATUSES: tuple[str, ...] = (
    TASK_COMPLETED,
    TASK_PARTIAL,
    TASK_BLOCKED,
    TASK_FAILED,
    TASK_CANCELLED,
)

# 这些停因说明「这一轮被提前收住了」，不是请求本身出错。
_INTERRUPTED_REASONS = frozenset(
    {"exhausted", "tool_failed", "repair_exhausted", "topic_full", "idle", "denied", "awaiting_approval"}
)


def execution_status_for(*, exit_reason: str = "", cancelled: bool = False) -> str:
    """运行是怎么结束的。只看过程事实，不看交付是否够用。"""
    reason = str(exit_reason or "")
    if cancelled or reason == "cancelled":
        return EXECUTION_CANCELLED
    if reason == "error":
        return EXECUTION_FAILED
    if reason in _INTERRUPTED_REASONS:
        return EXECUTION_INTERRUPTED
    return EXECUTION_FINISHED


@dataclass(frozen=True)
class Outcome:
    """一次执行的分层结果：运行状态与任务状态分开。

    运行状态回答「这一轮怎么结束的」，任务状态回答「用户要求做到哪一步」。
    否定结论是有效的科研判断，不影响两者。
    """

    execution_status: str = EXECUTION_FINISHED
    task_status: str = TASK_COMPLETED
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.execution_status not in EXECUTION_STATUSES:
            raise ValueError(f"不认识的运行状态：{self.execution_status}")
        if self.task_status not in TASK_STATUSES:
            raise ValueError(f"不认识的任务状态：{self.task_status}")

    @property
    def completed(self) -> bool:
        return self.task_status == TASK_COMPLETED

    def to_dict(self) -> dict:
        return {
            "execution_status": self.execution_status,
            "task_status": self.task_status,
            "reasons": list(self.reasons),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Outcome":
        if not isinstance(data, dict):
            return cls()
        reasons = data.get("reasons")
        return cls(
            execution_status=str(data.get("execution_status") or EXECUTION_FINISHED),
            task_status=str(data.get("task_status") or TASK_COMPLETED),
            reasons=tuple(str(item) for item in reasons) if isinstance(reasons, list) else (),
        )


def classify_outcome(
    *,
    exit_reason: str = "",
    cancelled: bool = False,
    has_answer: bool = False,
    produced_refs: tuple[str, ...] | list[str] = (),
    deliverables: tuple[dict, ...] | list[dict] = (),
    missing_required: tuple[str, ...] | list[str] = (),
    declared_status: str = "",
    declared_gaps: tuple[str, ...] | list[str] = (),
    unresolved_failures: tuple[str, ...] | list[str] = (),
) -> Outcome:
    """按显式交付条件定任务状态。

    - 取消优先，直接 cancelled；
    - 子任务的结构化声明是主依据；框架只做降级复核，不会把受阻或失败升成完成；
    - 既没有正式回答、也没有可核对交付：正常退出按 blocked，运行出错按 failed；
    - 点名要的产物没回来、或自述有缺口：partial；
    - 已恢复的错误只进审计（`reasons`），不挡 completed。
    """
    execution = execution_status_for(exit_reason=exit_reason, cancelled=cancelled)
    reasons: list[str] = []
    answer = bool(has_answer)
    refs = tuple(str(item) for item in produced_refs if str(item))
    readable = any(bool(item.get("readable")) for item in deliverables if isinstance(item, dict))
    delivered = bool(refs or readable)

    if execution == EXECUTION_INTERRUPTED and exit_reason:
        reasons.append(f"本轮以 {exit_reason} 收住")
    if unresolved_failures:
        reasons.append("未恢复的工具失败：" + "、".join(str(item) for item in unresolved_failures))

    if execution == EXECUTION_CANCELLED:
        return Outcome(execution_status=execution, task_status=TASK_CANCELLED, reasons=tuple(reasons))

    gaps = tuple(str(item) for item in declared_gaps if str(item))
    missing = tuple(str(item) for item in missing_required if str(item))
    declared = str(declared_status or "")

    if declared == TASK_BLOCKED:
        return Outcome(execution_status=execution, task_status=TASK_BLOCKED, reasons=tuple(reasons))
    if declared == TASK_FAILED:
        return Outcome(execution_status=execution, task_status=TASK_FAILED, reasons=tuple(reasons))
    if not answer and not delivered:
        reasons.append("没有正式回答，也没有可核对的交付")
        # 请求本身出错 => failed；正常结束却什么都没交出 => blocked。
        task = TASK_FAILED if execution == EXECUTION_FAILED else TASK_BLOCKED
        return Outcome(execution_status=execution, task_status=task, reasons=tuple(reasons))
    if missing:
        reasons.append("未交付要求的产物：" + "、".join(missing))
        return Outcome(execution_status=execution, task_status=TASK_PARTIAL, reasons=tuple(reasons))
    if declared == TASK_PARTIAL or gaps:
        reasons.extend(gaps)
        return Outcome(execution_status=execution, task_status=TASK_PARTIAL, reasons=tuple(reasons))
    if not answer:
        # 有文件但没有给用户看的正文：不能算完成，交给父会话补交说明。
        reasons.append("有交付物但没有正式回答")
        return Outcome(execution_status=execution, task_status=TASK_PARTIAL, reasons=tuple(reasons))
    if execution == EXECUTION_FAILED:
        # 请求本身出错：只有已确认的正文与交付都在、且子任务自己说完成了，
        # 才按完成收下；否则按「有部分结果 / 失败」区分。
        if declared == TASK_COMPLETED and answer and not missing:
            # 子任务自己确认完成、正文与产物都在：收尾失败只进审计。
            return Outcome(execution_status=execution, task_status=TASK_COMPLETED, reasons=tuple(reasons))
        if answer or delivered:
            return Outcome(execution_status=execution, task_status=TASK_PARTIAL, reasons=tuple(reasons))
        return Outcome(execution_status=execution, task_status=TASK_FAILED, reasons=tuple(reasons))
    return Outcome(execution_status=execution, task_status=TASK_COMPLETED, reasons=tuple(reasons))
