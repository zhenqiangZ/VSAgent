"""意图验证：在编译之前把明显不成立或指代不清的意图拦下来。

**纯规则，不调用模型。** 规则能查“结构是否齐全、引用是否存在、操作是否可执行”，
查不了“是否真的理解了用户的科学问题”。真正的语义复核需要第二次模型调用，
默认不做。排除项只按原话保留，不参与角色取舍。

四种结果：

- `accept`：继续编译与路由。
- `clarify`：有歧义或关键信息缺失，先问用户。
- `update`：解析有效，但必须先修改已有任务规格再执行。
- `reject`：请求无效，或当前条件下做不了。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from vsagent.core.agent.planning.context_resolver import ContextBundle
from vsagent.core.agent.roles import catalog
from vsagent.core.agent.roles.contracts import IntentSpec, TaskSpec
from vsagent.core.agent.roles.templates import TEMPLATES, template_for

PRONOUNS: tuple[str, ...] = (
    "它",
    "这个",
    "那个",
    "之前",
    "刚才",
    "第一个",
    "第二个",
    "第三个",
    "上一个",
    "下一个",
)
"""这些说法没有明确引用时，说明指代还没解开。"""

HANDLE_REF = re.compile(r"^[a-z][a-z0-9_]*#\d+$")
"""登记表引用，例如 `pocket#1`、`ligandset#3`。"""

DATABASE_REF = re.compile(
    r"^(?:[A-Za-z]{1,5}\d{3,}|CHEMBL\d+|NCT\d+|DOI:?10\.\S+|https?://\S+)$",
    re.IGNORECASE,
)
"""数据库编号或网址。它们不要求先登记，交给检索工具解析。"""

FILE_SUFFIXES: tuple[str, ...] = (
    ".csv",
    ".tsv",
    ".sdf",
    ".mol2",
    ".pdb",
    ".cif",
    ".mmcif",
    ".json",
    ".jsonl",
    ".txt",
    ".xlsx",
    ".parquet",
)

CONFIRM_OPERATIONS: frozenset[str] = frozenset({"prepare", "docking", "affinity"})
"""这些操作会改共享状态或花较长时间，计划里应当有确认点。"""


STATUS_WORDS: dict[str, str] = {
    "invalidated": "已失效",
    "superseded": "已被替代",
    "needs_revalidation": "待重新验证",
    "archived": "已归档",
}
"""仍在登记表里、但不能直接使用的状态；缺键表示从未登记。"""


@dataclass(frozen=True)
class Reason:
    code: str
    field: str
    message: str
    handle: str = ""
    status: str = ""
    candidates: tuple[str, ...] = ()
    action: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "field": self.field,
            "message": self.message,
            "handle": self.handle,
            "status": self.status,
            "candidates": list(self.candidates),
            "action": self.action,
        }


@dataclass(frozen=True)
class Verdict:
    decision: str
    reasons: tuple[Reason, ...] = ()
    clarification: tuple[str, ...] = ()

    @property
    def blocked(self) -> bool:
        return self.decision in ("clarify", "reject")

    def to_dict(self) -> dict[str, object]:
        return {
            "decision": self.decision,
            "reasons": [item.to_dict() for item in self.reasons],
            "clarification": list(self.clarification),
        }


class IntentValidator:
    """规则验证器。同一份输入两次验证结果一致。"""

    def validate(
        self,
        intent: IntentSpec,
        bundle: ContextBundle | None = None,
        *,
        current: TaskSpec | None = None,
    ) -> Verdict:
        reasons: list[Reason] = []
        questions: list[str] = []

        self._shape(intent, reasons, questions)
        self._references(intent, bundle, reasons, questions)
        self._completeness(intent, bundle, current, reasons, questions)
        self._executability(intent, reasons)
        self._authorization(intent, reasons)

        if any(item.code == "unknown_operation" for item in reasons):
            return Verdict("reject", tuple(reasons), tuple(questions))
        if questions:
            return Verdict("clarify", tuple(reasons), tuple(dict.fromkeys(questions)))
        if intent.task_relation in ("modify", "compare") and current is not None:
            return Verdict("update", tuple(reasons), ())
        return Verdict("accept", tuple(reasons), ())

    @staticmethod
    def _shape(
        intent: IntentSpec, reasons: list[Reason], questions: list[str]
    ) -> None:
        if not intent.goal.strip():
            reasons.append(Reason("empty_goal", "goal", "没有说清要做什么"))
        if intent.conversation_action == "execute" and intent.task_relation in (
            "new",
            "modify",
            "compare",
        ) and not intent.operations:
            questions.append("这次要交给哪个子 Agent 做？")
        if intent.conversation_action in ("status_query", "ask_result", "cancel", "chat"):
            if intent.operations:
                reasons.append(
                    Reason(
                        "operation_in_query",
                        "operations",
                        f"{intent.conversation_action} 这一轮不该选操作",
                    )
                )
        if intent.task_relation == "compare" and len(intent.objects) < 2:
            questions.append("要比较哪两组对象？请指出两个已有对象。")

    @staticmethod
    def _references(
        intent: IntentSpec,
        bundle: ContextBundle | None,
        reasons: list[Reason],
        questions: list[str],
    ) -> None:
        if bundle is None:
            return
        for index, item in enumerate(intent.objects):
            field = f"objects[{index}]"
            if item.origin in ("existing", "current"):
                if item.ref in bundle.refs:
                    continue
                if HANDLE_REF.match(item.ref):
                    status = str(bundle.states.get(item.ref) or "")
                    if status in STATUS_WORDS:
                        kind = item.ref.split("#", 1)[0]
                        candidates = tuple(
                            ref
                            for ref in bundle.candidates.get(kind, ())
                            if ref != item.ref
                        )[:5]
                        candidate_text = (
                            "可用候选为 " + "、".join(candidates)
                            if candidates
                            else "同类目前没有可用候选"
                        )
                        action = (
                            f"改用 {candidates[0]} 重新调用 route_intent"
                            if candidates
                            else f"先重新产出可用的 {kind}，或请用户确认替代对象"
                        )
                        message = (
                            f"{item.label} 指向的 {item.ref} {STATUS_WORDS[status]}，"
                            f"{candidate_text}；{action}。"
                        )
                        reasons.append(
                            Reason(
                                "unavailable_reference",
                                field,
                                message,
                                handle=item.ref,
                                status=status,
                                candidates=candidates,
                                action=action,
                            )
                        )
                        questions.append(message)
                        continue
                    questions.append(
                        f"{item.label} 指向的 {item.ref} 在已有对象里找不到，"
                        "请确认是哪一个。"
                    )
                    continue
                if _is_file_ref(item.ref) and not _provided(intent, item.ref):
                    questions.append(
                        f"{item.label} 指向的文件 {item.ref} 还没有登记，"
                        "请确认路径，或者先把它导入。"
                    )
                    continue
                reasons.append(
                    Reason(
                        "unregistered_reference",
                        field,
                        f"{item.label} 的 {item.ref} 不在登记表里；"
                        + (
                            "它是数据库编号或网址，交给检索工具解析，不因此追问。"
                            if DATABASE_REF.match(item.ref)
                            else "按自由文本名称处理，由领域工具核对；不因此阻断本轮。"
                        ),
                    )
                )
                continue
            if not item.ref and any(word in item.label for word in PRONOUNS):
                reasons.append(
                    Reason(
                        "unresolved_reference",
                        field,
                        f"{item.label} 还没有落到具体引用",
                    )
                )
                questions.append(f"{item.label} 指的是哪一个已有对象？")

    @staticmethod
    def _completeness(
        intent: IntentSpec,
        bundle: ContextBundle | None,
        current: TaskSpec | None,
        reasons: list[Reason],
        questions: list[str],
    ) -> None:
        if intent.conversation_action != "execute":
            return
        if intent.task_relation in ("continue", "resume") and current is not None:
            return
        has_anchor = bool(intent.objects or intent.inputs)
        if bundle is not None and (bundle.refs or bundle.artifacts):
            has_anchor = True
        if current is not None and (
            current.roles or current.subgoals or current.required_outputs
        ):
            has_anchor = True
        if not has_anchor:
            questions.append("要研究哪个靶点、结构或对象？")

    @staticmethod
    def _executability(intent: IntentSpec, reasons: list[Reason]) -> None:
        for operation in intent.operations:
            if operation not in catalog.AGENTS:
                reasons.append(
                    Reason("unknown_operation", "operations", f"没有这个角色：{operation}")
                )
                continue
            if operation not in TEMPLATES:
                reasons.append(
                    Reason("missing_template", "operations", f"{operation} 没有编译模板")
                )

    @staticmethod
    def _authorization(intent: IntentSpec, reasons: list[Reason]) -> None:
        for operation in intent.operations:
            if operation not in CONFIRM_OPERATIONS:
                continue
            approvals = template_for(operation).approval_points
            if not approvals:
                reasons.append(
                    Reason(
                        "missing_approval",
                        "operations",
                        f"{operation} 需要用户确认，但模板里没有确认点",
                    )
                )


def _is_file_ref(ref: str) -> bool:
    text = str(ref).strip()
    if "/" in text or "\\" in text:
        return True
    return text.lower().endswith(FILE_SUFFIXES)


def _provided(intent: IntentSpec, ref: str) -> bool:
    """用户已经在 inputs 里写过的路径或引用，不再要求它先登记。"""
    wanted = str(ref).strip()
    name = wanted.replace("\\", "/").rsplit("/", 1)[-1]
    for value in intent.inputs.values():
        values = value if isinstance(value, (list, tuple)) else (value,)
        for item in values:
            text = str(item).strip()
            if text == wanted or text.replace("\\", "/").rsplit("/", 1)[-1] == name:
                return True
    return False
