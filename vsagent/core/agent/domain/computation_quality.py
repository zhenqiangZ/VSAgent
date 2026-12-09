"""计算结果的四层质量与来源字段。

质量只回答输入是否满足前提、执行是否完整、输出是否可交付，不把分数分布
这类描述性统计当成质量判据。总体状态由三层派生，不写进产物作为独立评分。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

STATUSES: tuple[str, ...] = ("ok", "warn", "fail")
STATUS_RANK = {"ok": 0, "warn": 1, "fail": 2}
STATUS_LABELS = {"ok": "正常", "warn": "有告警", "fail": "不可用"}

_ALIASES = {
    "completed": "ok",
    "complete": "ok",
    "passed": "ok",
    "partial": "warn",
    "degraded": "warn",
    "failed": "fail",
    "timeout": "fail",
}

# 通用局限与配置相关局限分开。配置相关的那几条只在本次确实如此时写入，
# 以后支持多构象或柔性受体时不用先改这里的事实描述。
METHOD_SCOPE: dict[str, dict[str, Any]] = {
    "docking": {
        "general": (
            "对接分不是结合自由能。",
            "只在同一受体、同一盒子、同一引擎内比较分数。",
        ),
        "configured": {
            "rigid_receptor": "受体按刚性处理。",
            "flexible_receptor": "受体按柔性处理。",
            "single_conformation": "受体只取一个构象。",
        },
    },
    "affinity": {
        "general": (
            "pK 是模型预测值，不是实验值。",
            "只在训练受体、口袋与模型范围内解释。",
        ),
        "configured": {},
    },
    "interaction": {
        "general": (
            "相互作用频率描述当前位姿集合，不等于结合机制。",
            "覆盖率不跨证据类别或受体合并。",
        ),
        "configured": {},
    },
    "ranking": {
        "general": (
            "平均秩只表示多路名次，不是物理量。",
            "只比较同源可比的分数。",
        ),
        "configured": {},
    },
}

PROTOCOL_FIELDS: tuple[str, ...] = (
    "method",
    "engine",
    "engine_version",
    "receptor_fingerprint",
    "pocket_or_box",
    "scoring_function",
    "model_fingerprint",
    "parameter_fingerprint",
)

REQUIRED_PROTOCOL_FIELDS: dict[str, tuple[str, ...]] = {
    "docking": (
        "engine",
        "receptor_fingerprint",
        "pocket_or_box",
        "scoring_function",
        "parameter_fingerprint",
    ),
    "affinity": (
        "engine",
        "receptor_fingerprint",
        "pocket_or_box",
        "model_fingerprint",
        "parameter_fingerprint",
    ),
    "interaction": ("engine", "parameter_fingerprint"),
    "ranking": ("parameter_fingerprint",),
}


def normalize_status(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in STATUSES:
        return text
    return _ALIASES.get(text, "warn")


def _clean(values: Iterable[Any]) -> list[str]:
    out: list[str] = []
    for value in values:
        text = str(value).strip()
        if text and text not in out:
            out.append(text)
    return out


def block(
    *,
    input_status: Any = "ok",
    input_issues: Sequence[Any] = (),
    execution_status: Any = "ok",
    execution_issues: Sequence[Any] = (),
    result_status: Any = "ok",
    result_issues: Sequence[Any] = (),
    scope: str = "",
    limits: Sequence[Any] = (),
) -> dict[str, Any]:
    return {
        "input": {
            "status": normalize_status(input_status),
            "issues": _clean(input_issues),
        },
        "execution": {
            "status": normalize_status(execution_status),
            "issues": _clean(execution_issues),
        },
        "result": {
            "status": normalize_status(result_status),
            "issues": _clean(result_issues),
        },
        "conclusion": {
            "scope": str(scope).strip(),
            "limits": _clean(limits),
        },
    }


def overall_status(quality: Mapping[str, Any] | None) -> str:
    if not isinstance(quality, Mapping):
        return "warn"
    ranks = []
    for layer in ("input", "execution", "result"):
        item = quality.get(layer)
        status = item.get("status") if isinstance(item, Mapping) else ""
        ranks.append(STATUS_RANK[normalize_status(status)])
    return STATUSES[max(ranks)]


def summary(quality: Mapping[str, Any] | None) -> str:
    if not isinstance(quality, Mapping):
        return "质量：缺少质量描述。"
    parts = []
    first_issue = ""
    for layer in ("input", "execution", "result"):
        item = quality.get(layer)
        item = item if isinstance(item, Mapping) else {}
        parts.append(STATUS_LABELS[normalize_status(item.get("status"))])
        issues = item.get("issues") or []
        if not first_issue and issues:
            first_issue = str(issues[0])
    text = f"质量：输入{parts[0]}、执行{parts[1]}、结果{parts[2]}。"
    if first_issue:
        text += f" {first_issue}"
    return text


def meta(quality: Mapping[str, Any] | None) -> dict[str, str]:
    return {"status": overall_status(quality), "summary": summary(quality)}


def scope_limits(method: str, *, configuration: Sequence[str] = ()) -> list[str]:
    entry = METHOD_SCOPE.get(str(method).strip(), {})
    limits = list(entry.get("general") or ())
    configured = entry.get("configured") or {}
    for key in configuration:
        text = configured.get(key)
        if text:
            limits.append(text)
    return _clean(limits)


def protocol_signature(
    *,
    method: str = "",
    engine: str = "",
    engine_version: str = "",
    receptor_fingerprint: str = "",
    pocket_or_box: Mapping[str, Any] | None = None,
    scoring_function: str = "",
    model_fingerprint: str = "",
    parameter_fingerprint: str = "",
) -> dict[str, Any]:
    return {
        "method": str(method).strip(),
        "engine": str(engine).strip(),
        "engine_version": str(engine_version).strip(),
        "receptor_fingerprint": str(receptor_fingerprint).strip(),
        "pocket_or_box": dict(pocket_or_box or {}),
        "scoring_function": str(scoring_function).strip(),
        "model_fingerprint": str(model_fingerprint).strip(),
        "parameter_fingerprint": str(parameter_fingerprint).strip(),
    }


def provenance(
    *,
    parent_handles: Sequence[Any] = (),
    input_fingerprints: Sequence[Any] = (),
    shared_pose_refs: Sequence[Any] = (),
    shared_receptor_refs: Sequence[Any] = (),
    derived_from: Sequence[Any] = (),
) -> dict[str, list[str]]:
    return {
        "parent_handles": _clean(parent_handles),
        "input_fingerprints": _clean(input_fingerprints),
        "shared_pose_refs": _clean(shared_pose_refs),
        "shared_receptor_refs": _clean(shared_receptor_refs),
        "derived_from": _clean(derived_from),
    }


def protocol_gaps(protocol: Mapping[str, Any] | None, method: str) -> list[str]:
    if not isinstance(protocol, Mapping):
        return ["协议签名"]
    fields = REQUIRED_PROTOCOL_FIELDS.get(str(method).strip(), ())
    return [name for name in fields if not _filled(protocol.get(name))]


def provenance_gaps(provenance: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(provenance, Mapping):
        return ["来源字段"]
    gaps: list[str] = []
    if not provenance.get("parent_handles") and not provenance.get("input_fingerprints"):
        gaps.append("父产物与输入指纹")
    return gaps


def _filled(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return True
