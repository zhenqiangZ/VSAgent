"""输入句柄的可用性核对。

验收、交付闸门与派发复用都问同一个问题：这条记录引用的句柄还在不在、
状态还能不能用、指纹有没有变。三处各写一份迟早会有一处漏掉指纹。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from vsagent.core.agent.state.ledger import STATUS_ACTIVE, STATUS_PROVISIONAL

_HANDLE_LIKE = re.compile(r"^(receptor|ligandset|artifact)\s*#\s*\d+$")


def handle_like(value: Any) -> bool:
    """只有登记表里的句柄写法参与可用性核对，描述性文字不猜。"""
    return isinstance(value, str) and bool(_HANDLE_LIKE.match(value.strip()))

USABLE = (STATUS_ACTIVE, STATUS_PROVISIONAL)


def handle_tokens(value: Any) -> tuple[str, ...]:
    """从一段文字里挑出句柄。描述性文字直接跳过。"""
    if isinstance(value, (list, tuple, set)):
        parts = [str(item) for item in value]
    else:
        parts = str(value or "").replace("，", "、").replace(",", "、").split("、")
    out: list[str] = []
    for part in parts:
        token = part.strip()
        if handle_like(token) and token not in out:
            out.append(token)
    return tuple(out)


def unusable(
    values: Iterable[Any],
    ledger: Any,
    *,
    fingerprints: Mapping[str, str] | None = None,
) -> tuple[tuple[str, str], ...]:
    """返回（句柄, 原因）。空元组表示这些引用都还能用。"""
    if ledger is None:
        return ()
    reconcile = getattr(ledger, "reconcile", None)
    if callable(reconcile):
        reconcile()
    known = dict(fingerprints or {})
    table = {str(entry.handle): entry for entry in ledger.entries()}
    found: list[tuple[str, str]] = []
    for value in values:
        for token in handle_tokens(value):
            if any(handle == token for handle, _ in found):
                continue
            entry = table.get(token)
            if entry is None:
                found.append((token, "登记表里没有这一条"))
                continue
            status = str(getattr(entry, "status", STATUS_ACTIVE))
            if status not in USABLE:
                found.append((token, f"状态为 {status}"))
                continue
            file_state = str(getattr(entry, "file_state", "ok"))
            if file_state != "ok":
                found.append((token, f"文件状态为 {file_state}"))
                continue
            expected = str(known.get(token) or "")
            fingerprint = str(getattr(entry, "fingerprint", "") or "")
            if expected and fingerprint and expected != fingerprint:
                found.append((token, "内容与登记时不同"))
    return tuple(found)


def versions(
    values: Iterable[Any],
    ledger: Any,
) -> dict[str, str]:
    """输入句柄当前版本摘要；同名句柄状态或内容变化会改变复用指纹。"""
    if ledger is None:
        return {}
    reconcile = getattr(ledger, "reconcile", None)
    if callable(reconcile):
        reconcile()
    table = {str(entry.handle): entry for entry in ledger.entries()}
    out: dict[str, str] = {}
    for value in values:
        for token in handle_tokens(value):
            entry = table.get(token)
            if entry is None:
                out[token] = "missing"
                continue
            out[token] = "|".join(
                str(getattr(entry, field, "") or "")
                for field in ("status", "fingerprint", "content_fingerprint", "file_state")
            )
    return out


def message(items: Iterable[tuple[str, str]]) -> str:
    return "；".join(f"{handle}：{reason}" for handle, reason in items)
