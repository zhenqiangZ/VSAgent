"""输入引用的类型化解析与核对。

这里只处理声明与登记表层面的确定性判断：

- 机器字段必须是纯句柄；带说明、路径或对象结构的值明确报 ``invalid_ref``；
- 未识别、失效、缺失文件、版本变化分别给出稳定的原因码；
- 无登记表时不得把对象当成有效文件；
- 校验结果保留每个槽位，不能静默跳过任何一项。

文件复制、大小限制与清单发布在 ``execution/workspace.py``；验收、派发与报告
复用这里的同一套核对，避免每个调用方各写一份口径。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from vsagent.core.agent.state.ledger import (
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_PROVISIONAL,
)

_HANDLE_LIKE = re.compile(r"^(receptor|ligandset|artifact)\s*#\s*\d+$")
_HANDLE_CANON = re.compile(r"^(receptor|ligandset|artifact)#(\d+)$")
_SAFE_ASSET = re.compile(r"^[A-Za-z0-9_.-]+\Z")

USABLE = (STATUS_ACTIVE, STATUS_PROVISIONAL)

READY = "ready"
METADATA_ONLY = "metadata_only"
INVALID_REF = "invalid_ref"
UNKNOWN_REF = "unknown_ref"
DENIED = "denied"
MISSING_ASSET = "missing_asset"
OVERSIZE = "oversize"
UNSUPPORTED_FORMAT = "unsupported_format"
STALE_VERSION = "stale_version"
STAGE_FAILED = "stage_failed"

REASON_CODES = frozenset({
    READY, METADATA_ONLY, INVALID_REF, UNKNOWN_REF, DENIED,
    MISSING_ASSET, OVERSIZE, UNSUPPORTED_FORMAT, STALE_VERSION, STAGE_FAILED,
})

ALLOWED_SPEC_FIELDS = frozenset({"slot", "ref", "description", "assets", "required"})


class InputRefError(ValueError):
    """引用写法不合格；消息只描述字段规则，不回显宿主路径。"""

    code = INVALID_REF


@dataclass(frozen=True)
class InputSpec:
    """一个输入槽位的目标契约。

    ``input_refs`` 只保存槽位到纯句柄的映射；说明、资源需求和必要性放在这里。
    """

    slot: str
    ref: str
    description: str = ""
    assets: tuple[str, ...] | None = None
    required: bool = True
    source: str = "delegation"

    def fields(self) -> dict[str, Any]:
        """当前任务的结构化元数据（不含句柄本身）。"""
        return {
            "description": self.description,
            "assets": list(self.assets) if self.assets is not None else None,
            "required": bool(self.required),
            "source": self.source,
        }


@dataclass(frozen=True)
class InputIssue:
    """一个槽位/资源组合的异常；``code`` 是稳定原因码。"""

    slot: str
    ref: str
    code: str
    detail: str = ""
    required: bool = True
    asset: str = ""

    def render(self) -> str:
        reason = self.code
        if self.detail:
            reason += f"（{self.detail}）"
        return f"{self.slot or self.ref}：{reason}"


@dataclass(frozen=True)
class DeclaredInputs:
    """一次声明解析的结果：有效项保留，非法项带槽位定位。"""

    specs: tuple[InputSpec, ...] = ()
    issues: tuple[InputIssue, ...] = ()
    declared: int = 0

    @property
    def ok(self) -> bool:
        return not self.issues


def handle_like(value: Any) -> bool:
    """只有登记表里的纯句柄写法算引用，描述性文字与路径都不猜。"""
    return isinstance(value, str) and bool(_HANDLE_LIKE.fullmatch(value.strip()))


def parse_ref(value: Any, *, field: str = "ref") -> str:
    """严格解析一个机器引用字段；失败抛 `InputRefError`。"""
    if not isinstance(value, str):
        raise InputRefError(
            f"{field} 应当是字符串句柄，收到 {type(value).__name__}；"
            "不要把对象或字典当引用"
        )
    text = value.strip()
    if not text:
        raise InputRefError(f"{field} 不能为空")
    if not handle_like(text):
        raise InputRefError(
            f"{field} 不是纯句柄：引用字段只接受 <类型>#<序号>，"
            "说明请放进描述字段，路径不能当作已交付文件"
        )
    match = _HANDLE_CANON.fullmatch(text.replace(" ", ""))
    if match is None:
        raise InputRefError(f"{field} 不是合法句柄")
    return f"{match.group(1)}#{match.group(2)}"


def _asset_list(value: Any, slot: str) -> tuple[tuple[str, ...] | None, InputIssue | None]:
    if value is None:
        return None, None
    if not isinstance(value, list):
        return None, InputIssue(
            slot, "", INVALID_REF, "assets 应当是受控逻辑资源名数组", True
        )
    assets: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            return None, InputIssue(
                slot, "", INVALID_REF, f"assets[{index}] 应当是非空逻辑资源名", True
            )
        name = item.strip()
        if (
            "/" in name
            or "\\" in name
            or ".." in name
            or name.startswith(".")
            or not _SAFE_ASSET.fullmatch(name)
        ):
            return None, InputIssue(
                slot, "", DENIED,
                "assets 只接受受控逻辑资源名，不接受绝对或相对宿主路径",
                True, asset=name[:80],
            )
        if name not in assets:
            assets.append(name)
    return tuple(assets), None


def _spec_from_mapping(
    slot: str,
    ref_raw: Any,
    meta: Mapping[str, Any] | None,
    *,
    source: str = "delegation",
) -> tuple[InputSpec | None, list[InputIssue]]:
    """从槽位、引用与可选元数据构造类型化规格。"""
    issues: list[InputIssue] = []
    if not isinstance(slot, str) or not slot.strip():
        issues.append(InputIssue(str(slot), "", INVALID_REF, "slot 必须是非空用途说明", True))
        return None, issues
    clean_slot = slot.strip()
    try:
        ref = parse_ref(ref_raw, field=f"inputs[{clean_slot}].ref")
    except InputRefError as error:
        issues.append(InputIssue(
            clean_slot,
            str(ref_raw)[:120] if isinstance(ref_raw, str) else "",
            INVALID_REF, str(error), True,
        ))
        return None, issues

    description = ""
    assets: tuple[str, ...] | None = None
    required = True
    source_value = source
    if meta is not None:
        if not isinstance(meta, Mapping):
            issues.append(InputIssue(clean_slot, ref, INVALID_REF, "槽位元数据应当是对象", True))
            return None, issues
        unknown = sorted(
            str(key) for key in meta
            if str(key) not in {"description", "assets", "required", "source"}
        )
        if unknown:
            issues.append(InputIssue(
                clean_slot, ref, INVALID_REF,
                "槽位元数据包含不认识的字段：" + "、".join(unknown), True,
            ))
            return None, issues
        raw_description = meta.get("description", "")
        if raw_description is None:
            raw_description = ""
        if not isinstance(raw_description, str):
            issues.append(InputIssue(clean_slot, ref, INVALID_REF, "description 应当是字符串", True))
            return None, issues
        description = raw_description.strip()
        raw_required = meta.get("required", True)
        if not isinstance(raw_required, bool):
            issues.append(InputIssue(clean_slot, ref, INVALID_REF, "required 应当是布尔值", True))
            return None, issues
        required = raw_required
        assets, asset_issue = _asset_list(meta.get("assets"), clean_slot)
        if asset_issue is not None:
            issues.append(InputIssue(
                clean_slot, ref, asset_issue.code, asset_issue.detail, required,
                asset=asset_issue.asset,
            ))
            return None, issues
        raw_source = meta.get("source")
        if raw_source is not None:
            if not isinstance(raw_source, str) or not raw_source.strip():
                issues.append(InputIssue(clean_slot, ref, INVALID_REF, "source 应当是非空字符串", True))
                return None, issues
            source_value = raw_source.strip()
    return InputSpec(
        slot=clean_slot, ref=ref, description=description,
        assets=assets, required=required, source=source_value,
    ), issues


def parse_declared_inputs(raw: Any) -> DeclaredInputs:
    """解析委派工具传入的 ``inputs``。

    支持两种声明形式：槽位到纯句柄映射，或目标契约对象数组
    ``{slot, ref, description, assets, required}``。两种形式共用同一套严格
    校验；带说明的机器字段会以 ``invalid_ref`` 定位到具体槽位。
    """
    if raw is None:
        return DeclaredInputs()
    specs: list[InputSpec] = []
    issues: list[InputIssue] = []
    declared = 0
    seen: set[str] = set()

    if isinstance(raw, Mapping):
        declared = len(raw)
        for key, value in raw.items():
            if not isinstance(key, str) or not key.strip():
                issues.append(InputIssue(str(key), "", INVALID_REF, "inputs 的键必须是非空用途说明", True))
                continue
            spec, problems = _spec_from_mapping(key, value, None)
            if spec is None:
                issues.extend(problems)
                continue
            if spec.slot in seen:
                issues.append(InputIssue(spec.slot, spec.ref, INVALID_REF, "slot 重复", spec.required))
                continue
            seen.add(spec.slot)
            specs.append(spec)
        return DeclaredInputs(tuple(specs), tuple(issues), declared)

    if isinstance(raw, list):
        declared = len(raw)
        for index, item in enumerate(raw):
            if not isinstance(item, Mapping):
                issues.append(InputIssue(
                    f"inputs[{index}]", "", INVALID_REF,
                    f"每项应当是对象，收到 {type(item).__name__}", True,
                ))
                continue
            unknown = sorted(str(key) for key in item if key not in ALLOWED_SPEC_FIELDS)
            if unknown:
                issues.append(InputIssue(
                    str(item.get("slot") or f"inputs[{index}]"), "", INVALID_REF,
                    "输入项包含不认识的字段：" + "、".join(unknown), True,
                ))
                continue
            slot_raw = item.get("slot")
            if not isinstance(slot_raw, str) or not slot_raw.strip():
                issues.append(InputIssue(
                    f"inputs[{index}]", "", INVALID_REF, "slot 必须是非空用途说明", True,
                ))
                continue
            slot = slot_raw.strip()
            if slot in seen:
                issues.append(InputIssue(slot, "", INVALID_REF, "slot 重复", True))
                continue
            seen.add(slot)
            meta = {key: item[key] for key in ("description", "assets", "required") if key in item}
            spec, problems = _spec_from_mapping(slot, item.get("ref"), meta)
            if spec is None:
                issues.extend(problems)
                continue
            specs.append(spec)
        return DeclaredInputs(tuple(specs), tuple(issues), declared)

    issues.append(InputIssue(
        "inputs", "", INVALID_REF,
        f"inputs 应当是对象或输入项数组，收到 {type(raw).__name__}", True,
    ))
    return DeclaredInputs((), tuple(issues), 1)


def specs_from_session(
    input_refs: Mapping[str, Any] | None,
    input_specs: Mapping[str, Any] | None = None,
) -> DeclaredInputs:
    """把会话上保存的槽位映射与结构化元数据还原为类型化规格。"""
    refs = input_refs if isinstance(input_refs, Mapping) else {}
    metadata = input_specs if isinstance(input_specs, Mapping) else {}
    specs: list[InputSpec] = []
    issues: list[InputIssue] = []
    for slot, value in refs.items():
        meta = metadata.get(slot) if isinstance(metadata, Mapping) else None
        if meta is not None and not isinstance(meta, Mapping):
            issues.append(InputIssue(str(slot), "", INVALID_REF, "槽位元数据应当是对象", True))
            continue
        spec, problems = _spec_from_mapping(str(slot), value, meta)
        if spec is None:
            issues.extend(problems)
        else:
            specs.append(spec)
    return DeclaredInputs(tuple(specs), tuple(issues), len(refs))


def strict_handles(values: Iterable[Any]) -> tuple[str, ...]:
    """只返回本身就是纯句柄的值；不从普通文本里抽取句柄。"""
    out: list[str] = []
    for value in values:
        if handle_like(value):
            token = parse_ref(value)
            if token not in out:
                out.append(token)
    return tuple(out)


def _entry_table(ledger: Any) -> dict[str, Any]:
    if ledger is None:
        return {}
    reconcile = getattr(ledger, "reconcile", None)
    if callable(reconcile):
        reconcile()
    entries = getattr(ledger, "entries", None)
    if not callable(entries):
        return {}
    try:
        try:
            rows = entries(include_archived=True, include_inactive=True)
        except TypeError:
            rows = entries()
    except Exception:
        return {}
    return {str(getattr(entry, "handle", "")): entry for entry in rows}


def validate_specs(
    specs: Iterable[InputSpec],
    ledger: Any,
    *,
    fingerprints: Mapping[str, str] | None = None,
) -> tuple[InputIssue, ...]:
    """核对每个声明槽位的引用格式、登记状态与版本；未识别项不跳过。"""
    items = tuple(specs)
    if not items:
        return ()
    if ledger is None:
        return tuple(InputIssue(
            spec.slot, spec.ref, DENIED,
            "没有可用的会话登记表，不能把登记对象当作有效文件", spec.required,
        ) for spec in items)
    table = _entry_table(ledger)
    known = dict(fingerprints or {})
    found: list[InputIssue] = []
    for spec in items:
        try:
            ref = parse_ref(spec.ref)
        except InputRefError as error:
            found.append(InputIssue(
                spec.slot, str(spec.ref)[:120], INVALID_REF, str(error), spec.required,
            ))
            continue
        entry = table.get(ref)
        if entry is None:
            found.append(InputIssue(spec.slot, ref, UNKNOWN_REF, "登记表里没有这一条", spec.required))
            continue
        status = str(getattr(entry, "status", STATUS_ACTIVE))
        if status == STATUS_ARCHIVED:
            found.append(InputIssue(spec.slot, ref, DENIED, "对象已归档", spec.required))
            continue
        if status not in USABLE:
            found.append(InputIssue(spec.slot, ref, STALE_VERSION, f"状态为 {status}", spec.required))
            continue
        file_state = str(getattr(entry, "file_state", "ok"))
        if file_state == "missing":
            found.append(InputIssue(spec.slot, ref, MISSING_ASSET, "登记对象没有可读文件", spec.required))
            continue
        if file_state == "stale":
            found.append(InputIssue(spec.slot, ref, STALE_VERSION, "文件内容与登记时不同", spec.required))
            continue
        if file_state != "ok":
            found.append(InputIssue(spec.slot, ref, STALE_VERSION, f"文件状态为 {file_state}", spec.required))
            continue
        expected = str(known.get(ref) or "")
        fingerprint = str(getattr(entry, "fingerprint", "") or "")
        if expected and fingerprint and expected != fingerprint:
            found.append(InputIssue(spec.slot, ref, STALE_VERSION, "内容与登记时不同", spec.required))
    return tuple(found)


def validate_values(
    values: Iterable[Any],
    ledger: Any,
    *,
    fingerprints: Mapping[str, str] | None = None,
) -> tuple[InputIssue, ...]:
    """核对一组纯句柄或含说明的机器字段。"""
    specs: list[InputSpec] = []
    issues: list[InputIssue] = []
    for index, value in enumerate(values, start=1):
        slot = f"输入 {index}"
        if not handle_like(value):
            issues.append(InputIssue(
                slot, str(value)[:120] if isinstance(value, str) else "",
                INVALID_REF, "机器引用字段不是纯句柄；不要从说明或路径中猜句柄", True,
            ))
            continue
        specs.append(InputSpec(slot=slot, ref=str(value).strip()))
    issues.extend(validate_specs(specs, ledger, fingerprints=fingerprints))
    return tuple(issues)


def unusable(
    values: Iterable[Any],
    ledger: Any,
    *,
    fingerprints: Mapping[str, str] | None = None,
) -> tuple[tuple[str, str], ...]:
    """返回（句柄或字段, 原因）。空元组表示这些引用都还能用。"""
    issues = validate_values(values, ledger, fingerprints=fingerprints)
    out: list[tuple[str, str]] = []
    for issue in issues:
        label = issue.ref or issue.slot
        reason = issue.code + (f"（{issue.detail}）" if issue.detail else "")
        if not any(handle == label for handle, _ in out):
            out.append((label, reason))
    return tuple(out)


def versions(values: Iterable[Any], ledger: Any) -> dict[str, str]:
    """输入句柄当前版本摘要；状态或内容变化会改变复用指纹。"""
    if ledger is None:
        return {}
    tokens = strict_handles(values)
    if not tokens:
        return {}
    table = _entry_table(ledger)
    out: dict[str, str] = {}
    for token in tokens:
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


def issue_message(issues: Iterable[InputIssue]) -> str:
    return "；".join(issue.render() for issue in issues)


def required_change_for(code: str, slot: str = "") -> str:
    """按原因码给出解除阻塞需要的最小变化；不使用措辞性描述做授权键。"""
    actions = {
        INVALID_REF: "在引用字段只填写纯句柄，并把说明放进描述字段后重新提交",
        UNKNOWN_REF: "确认对应对象并提供登记表中已有的有效引用",
        DENIED: "重新核对对象授权与当前任务可读范围",
        MISSING_ASSET: "准备已授权的只读文件并重新登记",
        OVERSIZE: "提供不超过大小限制的输入或拆分输入",
        UNSUPPORTED_FORMAT: "提供受控范围内的普通文件或目录",
        STALE_VERSION: "用当前有效版本重新登记该对象",
        STAGE_FAILED: "核对源文件与任务工作区后重新准备输入",
    }
    action = actions.get(str(code or ""), "补齐该槽位所需的已授权资源")
    target = f"{slot} " if slot else "该槽位"
    return f"请主控为 {target}{action}"


def required_change(issues: Iterable[InputIssue]) -> str:
    items = [item for item in issues if item.required]
    if not items:
        return ""
    return "；".join(dict.fromkeys(
        required_change_for(item.code, item.slot) for item in items
    ))


def blocked_message(
    *,
    affected_goal: str,
    issues: Iterable[InputIssue],
    completed_scope: Iterable[str] = (),
    required_change_text: str = "",
) -> str:
    """按固定模板生成确定性阻塞消息。缺可选项且目标已满足时不使用。"""
    items = [item for item in issues if item.required]
    if not items:
        return ""
    affected = str(affected_goal or "").strip() or "当前任务"
    slots = "、".join(dict.fromkeys(item.slot or item.ref for item in items)) or "无"
    reasons = "、".join(dict.fromkeys(item.code for item in items)) or DENIED
    done = [str(item).strip() for item in completed_scope if str(item).strip()]
    completed = "、".join(dict.fromkeys(done)) if done else "无"
    change = str(required_change_text or "").strip() or required_change(items)
    if not change:
        change = "补齐缺少的输入后重试"
    return (
        f"当前无法完成{affected}。缺少的输入为{slots}，原因为{reasons}。"
        f"已完成的部分为{completed}。继续此项工作需要{change}。"
    )
