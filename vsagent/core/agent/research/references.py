"""把假设里写的引用解析成当前会话里真实存在的条目。

为什么单独一份：`Hypothesis.evidence` 是自由文本，模型写「已有文献支持」也能过，
系统无法知道那篇文献是否检索过、结论是否真的支持这条判断。真正能核对的只有
登记表 handle 与科研对象 ID；这里回答「这个引用是否存在、属于哪一类、什么时候登记」，
不判断它是否支持这条假设——相关性由模型在 `evidence` 里解释。

与 `domain/dossier.py` 的 `_evidence_ref` 分开：那份故意接受 `pdb:`、`chembl:` 这类
外部编号，档案字段允许写数据库编号；假设的证据入口更严，只认本会话登记过的东西。
两份语义不同，合并会让档案工具开始拒绝合法输入。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from vsagent.core.agent.research.research_objects import (
    KINDS,
    ObjectError,
    make_id,
    split_id,
)
from vsagent.core.agent.state.ledger import (
    STATUS_ACTIVE,
    STATUS_PROVISIONAL,
    LedgerError,
    SessionLedger,
)

# 登记表只有三类 handle，格式固定；其他写法不猜。
_HANDLE = re.compile(r"^(receptor|ligandset|artifact)\s*#\s*(\d+)$")

# 假设不能用假设给自己作证，引用类别里去掉 hypothesis。
OBJECT_KINDS: tuple[str, ...] = tuple(kind for kind in KINDS if kind != "hypothesis")

# 报错时列几项现成的引用，模型不用凭记忆猜 handle。
AVAILABLE_LIMIT = 6


@dataclass(frozen=True)
class Resolved:
    """一条通过校验的引用。"""

    ref: str
    kind: str
    label: str
    created_at: float


def resolve(value: Any, ledger: SessionLedger, workspace: Any) -> Resolved | str:
    """解析一条引用；通过时返回 `Resolved`，否则返回一句给人看的错误。"""
    text = str(value or "").strip()
    if not text:
        return "evidence_refs 里每一项都要是非空字符串"

    if _HANDLE.match(text):
        try:
            entry = ledger.get(text)
        except LedgerError:
            return f"evidence_refs 指向的条目不在登记表里：{text}"
        if entry.status not in (STATUS_ACTIVE, STATUS_PROVISIONAL):
            return f"evidence_refs 指向的条目 {entry.handle} 当前状态为 {entry.status}，不能作为证据"
        return Resolved(
            ref=str(entry.handle),
            kind=str(entry.handle.kind),
            label=entry.summary or str(entry.handle),
            created_at=entry.created_at,
        )

    head = text.split(":", 1)[0]
    if head == "hypothesis":
        return "假设不能引用自己或别的假设作证据；证据要指向产物、科研对象或文献记录"
    if head in OBJECT_KINDS and ":" in text:
        try:
            kind, key = split_id(text)
        except ObjectError:
            return f"evidence_refs 的科研对象 ID 读不出来：{text}"
        obj = workspace.get(make_id(kind, key))
        if obj is None:
            return f"evidence_refs 指向的对象不在工作区里：{text}"
        if obj.status != "active":
            return f"evidence_refs 指向的对象 {obj.id} 已停用，不能作为证据"
        return Resolved(
            ref=obj.id,
            kind=obj.kind,
            label=obj.label or obj.id,
            created_at=obj.created_at,
        )

    return (
        f"evidence_refs 只收登记表 handle 与科研对象 ID：{text}。"
        "文献编号与外部记录先用 add_evidence 登记，再引用 evidence: 对象"
    )


def available(ledger: SessionLedger, workspace: Any, limit: int = AVAILABLE_LIMIT) -> str:
    """报错时附一份现成引用，减少模型猜 handle。"""
    handles: list[str] = []
    for entry in ledger.entries()[-limit:]:
        kind = str(entry.meta.get("kind") or entry.handle.kind)
        handles.append(f"{entry.handle}（{kind}）")
    objects: list[str] = []
    for obj in workspace.find():
        if obj.kind in OBJECT_KINDS:
            objects.append(obj.id)
    objects = objects[-limit:]
    parts = []
    if handles:
        parts.append("登记表：" + "、".join(handles))
    if objects:
        parts.append("科研对象：" + "、".join(objects))
    return "；".join(parts) or "一条也没有"


def check(
    raw: Any,
    ledger: SessionLedger,
    workspace: Any,
    *,
    required: bool,
    label: str = "",
) -> tuple[list[str], list[Resolved]]:
    """校验一组引用。返回（问题清单, 通过项）；有问题时调用方整条不写。"""
    prefix = f"{label}：" if label else ""
    if raw is None:
        if required:
            return (
                [prefix + "机制假设需要 evidence_refs：至少指向一项已登记的结构、口袋、配体、序列、文献或实验证据"],
                [],
            )
        return [], []
    if not isinstance(raw, list):
        return [prefix + "evidence_refs 要写成数组，元素是 handle 或科研对象 ID"], []
    problems: list[str] = []
    resolved: list[Resolved] = []
    seen: set[str] = set()
    for value in raw:
        result = resolve(value, ledger, workspace)
        if isinstance(result, str):
            problems.append(prefix + result)
            continue
        if result.ref in seen:
            continue
        seen.add(result.ref)
        resolved.append(result)
    if required and not problems and not resolved:
        problems.append(
            prefix + "机制假设需要 evidence_refs：至少指向一项已登记的提示来源"
        )
    return problems, resolved
