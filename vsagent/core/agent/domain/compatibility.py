from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from vsagent.core.agent.state.ledger import (
    Entry,
    LedgerError,
    STATUS_ACTIVE,
    STATUS_PROVISIONAL,
    SessionLedger,
)
from ..tools import ToolError

_USABLE_STATUSES = (STATUS_ACTIVE, STATUS_PROVISIONAL)


@dataclass(frozen=True)
class PocketCompatibility:
    ok: bool
    code: str = ""
    message: str = ""
    frame: str = ""
    source_fingerprint: str = ""
    shared_receptor: str = ""


def frame_of(entry: Entry) -> str:
    """坐标参照帧。旧条目只写了 frame，新条目优先 coordinate_frame_id。"""
    raw = str(
        entry.meta.get("coordinate_frame_id")
        or entry.frame
        or entry.meta.get("frame")
        or ""
    ).strip()
    if raw:
        return raw
    pdb_id = str(entry.meta.get("pdb_id") or entry.meta.get("pdb") or "").strip()
    if not pdb_id:
        return ""
    chains = _chain_ids(entry.meta.get("chains"))
    return f"{pdb_id}:{chains[0]}" if len(chains) == 1 else pdb_id


def _chain_ids(raw: Any) -> list[str]:
    chains: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str) and item.strip():
                chains.append(item.strip())
            elif isinstance(item, dict):
                chain_id = str(item.get("chain_id") or "").strip()
                if chain_id:
                    chains.append(chain_id)
    return list(dict.fromkeys(chains))


def source_structure_fingerprint(
    ledger: SessionLedger,
    entry: Entry,
    _seen: set[str] | None = None,
) -> str:
    """这份产物最终来自哪份实验结构。

    prepared 受体的 `params.source_fingerprint` 与口袋的父受体指纹是现有数据里
    唯一能跨 handle 对齐来源的字段；两者都缺失时才退回条目自身的指纹。
    """
    seen = set() if _seen is None else _seen
    key = str(entry.handle)
    if key in seen:
        return ""
    seen.add(key)

    explicit = str(entry.meta.get("source_structure_fingerprint") or "").strip()
    if explicit:
        return explicit
    params = entry.meta.get("params")
    if isinstance(params, dict):
        fingerprint = str(params.get("source_fingerprint") or "").strip()
        if fingerprint and fingerprint != "unknown":
            return fingerprint
    for name in ("prepared_from", "receptor"):
        reference = str(entry.meta.get(name) or "").strip()
        if not reference:
            continue
        try:
            parent = ledger.get(reference)
        except LedgerError:
            continue
        if str(parent.handle) == key:
            continue
        found = source_structure_fingerprint(ledger, parent, seen)
        if found:
            return found
    return str(entry.fingerprint or "").strip()


def structure_ancestry(ledger: SessionLedger, entry: Entry) -> dict[str, Entry]:
    """自身与显式引用里的受体祖先。只保留受体，用来判断是否同一条结构线。"""
    found: dict[str, Entry] = {}
    frontier = [entry]
    while frontier:
        current = frontier.pop()
        key = str(current.handle)
        if key in found:
            continue
        found[key] = current
        references = [str(item) for item in current.parents]
        references.extend(
            str(current.meta.get(name) or "")
            for name in ("prepared_from", "receptor")
        )
        for reference in references:
            if not reference:
                continue
            try:
                parent = ledger.get(reference)
            except LedgerError:
                continue
            if str(parent.handle) not in found:
                frontier.append(parent)
    return {
        key: item
        for key, item in found.items()
        if item.handle.kind == "receptor"
    }


def _triple(value: Any, label: str) -> tuple[float, float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ToolError(f"口袋的 {label} 不是三个数：{value!r}")
    try:
        values = (float(value[0]), float(value[1]), float(value[2]))
    except (TypeError, ValueError):
        raise ToolError(f"口袋的 {label} 里有非数字：{value!r}") from None
    if not all(math.isfinite(item) for item in values):
        raise ToolError(f"口袋的 {label} 里有 NaN 或无穷大：{value!r}")
    return values


def box_of(entry: Entry) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    center = _triple(entry.meta.get("center"), "center")
    size = _triple(entry.meta.get("size"), "size")
    if any(item <= 0 for item in size):
        raise ToolError(f"口袋 {entry.handle} 的盒子边长不是正数：{size}")
    return center, size


def check_pocket_receptor(
    ledger: SessionLedger,
    pocket: Entry | str,
    receptor: Entry | str,
    *,
    require_prepared: bool = True,
    require_box: bool = True,
) -> PocketCompatibility:
    """同血缘、同坐标参照、同来源结构、状态可用，四条同时成立才放行。"""
    try:
        receptor_entry = ledger.get(receptor)
    except LedgerError as error:
        return PocketCompatibility(False, "receptor_missing", str(error))
    if receptor_entry.handle.kind != "receptor":
        return PocketCompatibility(
            False,
            "receptor_not_receptor",
            f"{receptor_entry.handle} 不是受体条目。",
        )
    if receptor_entry.status not in _USABLE_STATUSES:
        return PocketCompatibility(
            False,
            "receptor_not_usable",
            f"受体 {receptor_entry.handle} 当前状态是 {receptor_entry.status}，"
            "不能作为当前输入。",
        )
    if require_prepared and str(receptor_entry.meta.get("stage") or "") != "prepared":
        return PocketCompatibility(
            False,
            "receptor_not_prepared",
            "受体尚未满足输入要求：stage 不是 prepared。需要已制备的受体结构（PDB 与坐标参照）。",
        )

    try:
        pocket_entry = ledger.get(pocket)
    except LedgerError as error:
        return PocketCompatibility(False, "pocket_missing", str(error))
    if (
        pocket_entry.handle.kind != "artifact"
        or str(pocket_entry.meta.get("kind") or "") != "pocket"
    ):
        return PocketCompatibility(
            False,
            "pocket_not_pocket",
            f"{pocket_entry.handle} 不是口袋 artifact。",
        )
    if pocket_entry.status not in _USABLE_STATUSES:
        return PocketCompatibility(
            False,
            "pocket_not_usable",
            f"口袋 {pocket_entry.handle} 当前状态是 {pocket_entry.status}，"
            "不能作为当前输入。",
        )

    shared = set(structure_ancestry(ledger, pocket_entry)) & set(
        structure_ancestry(ledger, receptor_entry)
    )
    if not shared:
        return PocketCompatibility(
            False,
            "pocket_lineage_mismatch",
            f"口袋 {pocket_entry.handle} 不属于受体 {receptor_entry.handle}"
            "（不是当前受体）：两者不在同一条结构线上。"
            "换一个从这条受体算出的口袋。",
        )
    shared_receptor = sorted(shared)[0]

    pocket_frame = frame_of(pocket_entry)
    receptor_frame = frame_of(receptor_entry)
    if not pocket_frame or not receptor_frame or pocket_frame != receptor_frame:
        return PocketCompatibility(
            False,
            "pocket_frame_mismatch",
            f"口袋 {pocket_entry.handle} 的坐标系是 {pocket_frame or '未记录'}，"
            f"受体 {receptor_entry.handle} 是 {receptor_frame or '未记录'}："
            "两套结构没有叠合，中心不能直接套用。"
            "当前缺少可验证的坐标对应关系，无法直接使用已有位置。"
            "请提供有效对应关系或目标对象上的定义。",
            frame=receptor_frame,
            shared_receptor=shared_receptor,
        )

    pocket_fingerprint = source_structure_fingerprint(ledger, pocket_entry)
    receptor_fingerprint = source_structure_fingerprint(ledger, receptor_entry)
    if (
        not pocket_fingerprint
        or not receptor_fingerprint
        or pocket_fingerprint != receptor_fingerprint
    ):
        return PocketCompatibility(
            False,
            "pocket_structure_mismatch",
            f"口袋 {pocket_entry.handle} 与受体 {receptor_entry.handle} 的来源结构指纹不同："
            f"{pocket_fingerprint or '未记录'} / {receptor_fingerprint or '未记录'}。"
            "坐标系相同不足以说明盒子来自同一份结构。",
            frame=receptor_frame,
            source_fingerprint=receptor_fingerprint,
            shared_receptor=shared_receptor,
        )

    if require_box:
        try:
            box_of(pocket_entry)
        except ToolError as error:
            return PocketCompatibility(
                False,
                "pocket_box_invalid",
                str(error),
                frame=receptor_frame,
                source_fingerprint=receptor_fingerprint,
                shared_receptor=shared_receptor,
            )

    return PocketCompatibility(
        True,
        frame=receptor_frame,
        source_fingerprint=receptor_fingerprint,
        shared_receptor=shared_receptor,
    )
