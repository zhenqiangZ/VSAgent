from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from vsagent.core.agent.domain.compatibility import check_pocket_receptor
from vsagent.core.agent.roles import catalog
from vsagent.core.agent.roles.contracts.task import TaskSpec
from vsagent.core.agent.state.ledger import (
    Entry,
    LedgerError,
    SessionLedger,
    STATUS_ACTIVE,
    STATUS_PROVISIONAL,
)

_HANDLE_LIKE = re.compile(r"^(receptor|ligandset|artifact)\s*#\s*\d+$")

STATUS_UNBOUND = "unbound"


@dataclass(frozen=True)
class InputSlot:
    """一个输入键要什么对象。字段留给调用方按任务收窄，绑定本身只读目录默认。"""

    key: str
    expected_kind: str
    required: bool = False
    multiple: bool = False
    site_constraint: str = ""
    frame_constraint: str = ""
    accepts_provisional: bool = False


@dataclass(frozen=True)
class BoundInput:
    key: str
    handle: str
    kind: str
    status: str
    receptor_ref: str = ""
    site: str = ""
    frame: str = ""
    evidence_class: str = ""
    fingerprint: str = ""
    supersedes: str = ""


@dataclass(frozen=True)
class UnboundInput:
    key: str
    reason: str
    value: str = ""


@dataclass(frozen=True)
class InputBindings:
    bound: dict[str, tuple[BoundInput, ...]] = field(default_factory=dict)
    unbound: tuple[UnboundInput, ...] = ()
    requested: frozenset[str] = frozenset()

    def supplied_keys(self) -> frozenset[str]:
        return frozenset(self.bound)

    def missing(self, required: Iterable[str]) -> tuple[str, ...]:
        supplied = self.supplied_keys()
        return tuple(key for key in required if key not in supplied)

    def first(self, key: str) -> BoundInput | None:
        values = self.bound.get(key) or ()
        return values[0] if values else None

    def provisional_keys(self) -> tuple[str, ...]:
        return tuple(
            key
            for key, values in self.bound.items()
            if any(item.status == STATUS_PROVISIONAL for item in values)
        )

    def unusable_for(self, role: str) -> tuple[str, ...]:
        if catalog.ROLE_ACCEPTS_PROVISIONAL.get(role, False):
            return ()
        return self.provisional_keys()

    def notes(self) -> tuple[str, ...]:
        return tuple(
            f"{item.key}：{item.reason}" + (f"（{item.value}）" if item.value else "")
            for item in self.unbound
        )

    def as_dict(self) -> dict[str, list[dict[str, Any]]]:
        return {
            key: [
                {
                    "handle": item.handle,
                    "status": item.status,
                    "site": item.site,
                    "frame": item.frame,
                }
                for item in values
            ]
            for key, values in self.bound.items()
        }


def handle_like(value: Any) -> bool:
    return isinstance(value, str) and bool(_HANDLE_LIKE.match(value.strip()))


def prune_task_inputs(task: TaskSpec, ledger: SessionLedger | None) -> TaskSpec:
    """去掉任务规格里已失效或查不到的句柄，失效产物不再作为可用输入展示。"""
    if ledger is None:
        return task

    def usable(value: Any) -> bool:
        text = str(value or "").strip()
        if not handle_like(text):
            return True
        try:
            entry = ledger.get(text)
        except LedgerError:
            return False
        return entry.status in (STATUS_ACTIVE, STATUS_PROVISIONAL)

    scope = {
        key: value
        for key, value in (task.research_scope or {}).items()
        if usable(value)
    }
    inputs: dict[str, Any] = {}
    for key, raw in (task.available_inputs or {}).items():
        values = list(raw) if isinstance(raw, (list, tuple, set)) else [raw]
        kept = [value for value in values if usable(value)]
        if len(kept) == len(values):
            inputs[key] = raw
        elif kept:
            inputs[key] = kept if isinstance(raw, (list, tuple, set)) else kept[0]
    if scope == task.research_scope and inputs == task.available_inputs:
        return task
    return task.with_updates(research_scope=scope, available_inputs=inputs)


def bind(
    task: TaskSpec,
    ledger: SessionLedger,
    provided: Mapping[str, Any] | None = None,
    *,
    receptor: Any = None,
) -> InputBindings:
    """把任务输入与登记表输入解析成可用句柄。

    描述性文字永远不进入 `bound`。句柄存在、类型匹配、状态可用、口袋属于当前
    受体，四件事都过了才算绑定成功；其余情况逐条写进 `unbound` 并带原因。
    """
    requested = {
        str(key)
        for key in list(provided or {}) + list(task.available_inputs or {})
        if str(key) in catalog.INPUT_KINDS
    }
    receptor_key = _handle_text(receptor) or _handle_text(ledger.current_receptor())
    bound: dict[str, list[BoundInput]] = {}
    unbound: list[UnboundInput] = []
    for key in sorted(requested):
        values = _raw_values(provided, task.available_inputs, key)
        if not values:
            unbound.append(UnboundInput(key=key, reason="没有给出值"))
            continue
        for raw in values:
            item, reason = _bind_one(key, raw, ledger, receptor_key)
            if item is not None:
                if not any(existing.handle == item.handle for existing in bound.get(key, [])):
                    bound.setdefault(key, []).append(item)
            else:
                unbound.append(
                    UnboundInput(key=key, reason=reason, value=_value_text(raw))
                )
        if key not in catalog.MULTI_INPUT_KEYS and len(bound.get(key, [])) > 1:
            dropped = bound[key][1:]
            bound[key] = bound[key][:1]
            for item in dropped:
                unbound.append(
                    UnboundInput(
                        key=key,
                        reason="这个输入只接受一个句柄，多余的未绑定",
                        value=item.handle,
                    )
                )
    return InputBindings(
        bound={key: tuple(values) for key, values in bound.items()},
        unbound=tuple(unbound),
        requested=frozenset(requested),
    )


def slot_for(key: str, *, role: str = "") -> InputSlot:
    return InputSlot(
        key=key,
        expected_kind=catalog.INPUT_KINDS.get(key, ""),
        required=key in catalog.ROLE_REQUIRED_INPUTS.get(role, ()),
        multiple=key in catalog.MULTI_INPUT_KEYS,
        accepts_provisional=catalog.ROLE_ACCEPTS_PROVISIONAL.get(role, False),
    )


def _raw_values(
    provided: Mapping[str, Any] | None,
    available: Mapping[str, Any] | None,
    key: str,
) -> tuple[Any, ...]:
    out: list[Any] = []
    for source in (provided or {}, available or {}):
        raw = source.get(key)
        if raw is None:
            continue
        if isinstance(raw, (list, tuple, set)):
            out.extend(item for item in raw if item is not None)
        else:
            out.append(raw)
    return tuple(out)


def _bind_one(
    key: str,
    raw: Any,
    ledger: SessionLedger,
    receptor_key: str,
) -> tuple[BoundInput | None, str]:
    if isinstance(raw, Entry):
        entry: Entry | None = raw
    else:
        text = str(raw or "").strip()
        if not text:
            return None, "值是空的"
        if not handle_like(text):
            return None, "描述不是句柄，未参与绑定"
        try:
            entry = ledger.get(text)
        except LedgerError as error:
            return None, str(error)
    kind = str(entry.meta.get("kind") or entry.handle.kind)
    if not _kind_matches(key, entry, kind):
        expected = catalog.INPUT_KINDS.get(key, key)
        return None, f"类型不符：要 {expected}，收到 {kind}"
    if entry.status not in (STATUS_ACTIVE, STATUS_PROVISIONAL):
        return None, f"状态为 {entry.status}，不能作为当前输入"
    receptor_ref = str(entry.meta.get("receptor") or "")
    if key == "pocket" and receptor_key:
        verdict = check_pocket_receptor(
            ledger,
            entry,
            receptor_key,
            require_prepared=False,
            require_box=False,
        )
        if not verdict.ok:
            return None, verdict.message
    return (
        BoundInput(
            key=key,
            handle=str(entry.handle),
            kind=kind,
            status=entry.status,
            receptor_ref=receptor_ref,
            site=entry.site,
            frame=entry.frame,
            evidence_class=entry.evidence_class,
            fingerprint=entry.fingerprint,
            supersedes=entry.supersedes,
        ),
        "",
    )


def _kind_matches(key: str, entry: Entry, kind: str) -> bool:
    expected = catalog.INPUT_KINDS.get(key, "")
    if expected == "pocket":
        return entry.handle.kind == "artifact" and kind == "pocket"
    if expected == "ligand_set":
        return entry.handle.kind == "ligandset" or kind in ("ligandset", "ligand_set")
    if expected == "prepared_receptor":
        return entry.handle.kind == "receptor" and str(entry.meta.get("stage") or "") == "prepared"
    if expected == "prepared_ligand_set":
        return kind in ("ligandset", "ligand_set") and str(
            entry.meta.get("stage") or ""
        ) == "prepared"
    if expected == "docking_result":
        return kind == "docking"
    if expected == "affinity_scores":
        return kind in ("affinity", "affinity_scores", "scores")
    return False


def _handle_text(value: Any) -> str:
    handle = getattr(value, "handle", None)
    if handle is not None:
        return str(handle)
    if isinstance(value, str) and handle_like(value):
        return value.strip()
    return ""


def _value_text(value: Any) -> str:
    if isinstance(value, Entry):
        return str(value.handle)
    text = " ".join(str(value).split())
    return text if len(text) <= 80 else text[:79] + "…"
