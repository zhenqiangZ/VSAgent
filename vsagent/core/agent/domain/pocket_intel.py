from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from vsagent.core import local_llm
from vsagent.core.agent.state.ledger import (
    SessionLedger,
    fingerprint_parts,
    fingerprint_path,
)
from vsagent.core.paths import config_home
from ..tools import Tool, ToolResult, ToolSpec
from . import products, uniprot

__all__ = ["SearchPocketInformationTool", "domain_tools"]

PROMPT_VERSION = "pocket-prior-5"
POCKET_FILE = "pocket_intel.json"
MAX_PRIOR_POCKETS = 24
MAX_KEY_RESIDUES = 20
MAX_OVERVIEW_CHARS = 4000
MAX_POCKET_OVERVIEW_CHARS = 800
MAX_BASIS_CHARS = 400
MAX_GROUP_CHARS = 160
MAX_OTHER_CHARS = 800
CONFIDENCE_LEVELS = ("high", "medium", "low")
RESIDUE_PATTERN = re.compile(r"^[A-Z][0-9]+[A-Z]?$")
PRIOR_POCKET_FIELDS = {
    "name",
    "confidence",
    "structural_basis",
    "group_preference",
    "key_residues",
    "overview",
    "other_information",
}
PRIOR_SCHEMA = (
    '{"overview": "靶点口袋总览", "pockets": [{"name": "口袋名", '
    '"confidence": "high|medium|low", '
    '"structural_basis": "PDB、配体或文献依据，未知写空串", '
    '"group_preference": "适用组别、亚型或物种，未知写空串", '
    '"key_residues": ["K745"], '
    '"overview": "几何、理化性质、功能与成药性", '
    '"other_information": "别名、位置、已知配体、突变影响、争议等"}]}'
)


def pocket_intel_dir() -> Path:
    return config_home() / "pocket_intel"


def _name_key(name: str) -> str:
    text = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", str(name or "")).lower()
    return text.replace("bindingsite", "").replace("口袋", "").replace("位点", "")


def _prior_prompt(accession: str, *, correction: str = "") -> str:
    lines = [
        f"靶点：UniProt {accession}。",
        "只依据你训练中稳定的结构生物学知识，列出这个靶点所有已知或广泛报道的口袋，"
        "包括正构位点、变构位点、孔道内腔、融合肽或茎部口袋等有腔体的位点。",
        "每个候选先做空间检查：必须有可辨认的腔壁，能明确容纳小分子、肽段或抗体 CDR，"
        "才算封闭或半封闭腔。",
        "平坦或浅表表位、螺旋间凹槽、亚基界面、膜界面、胞内螺旋表面、门控残基带、"
        "铰链与单个功能残基都不算口袋：不要单独列出，最多写进主口袋的关键残基、"
        "特点或其他信息。",
        "同一腔体只列一次；孔道内腔与其中的门控区是同一个口袋，门控残基写进特点，"
        "不要拆成多条。",
        "宁少勿多；没有合格腔体时 pockets 给空数组。每个口袋都要有依据。",
        "每个口袋给出以下字段：",
        "- name：口袋名；别名写进 other_information。",
        "- structural_basis：结构依据，写 PDB 编号、共晶配体、文献或突变实验；"
        "没有把握就留空串。",
        "- group_preference：适用组别、亚型或物种；没有把握就留空串。",
        "- key_residues：一字母氨基酸加序号，例如 K745；只列能逐条对照结构或文献的残基，"
        "不要按固定步长推算或等距补全；不知道就给空数组。",
        "- overview：几何、理化性质、功能与成药性等特点。",
        "- other_information：位置、已知配体或化合物、突变影响、争议、覆盖度等。",
        "confidence 只能是 high、medium、low。最多列出 24 个口袋，"
        "每个最多 20 个关键残基。",
        "不编造 PDB 编号、配体、残基或活性数值。总说明不超过 4000 字。",
    ]
    if correction:
        lines.append(
            f"上一次输出未通过校验：{correction}。"
            "请逐条核对后重新生成完整 JSON，不要沿用未经验证的残基列表。"
        )
    return "\n".join(lines)


def _optional_text(value: Any, label: str, limit: int) -> tuple[str, str]:
    if value is None:
        return "", ""
    if not isinstance(value, str):
        return "", f"{label} 不是字符串"
    text = value.strip()
    if len(text) > limit:
        return "", f"{label} 有 {len(text)} 字，超过 {limit} 字上限"
    return text, ""


def _evenly_spaced_numbers(residues: Any) -> tuple[int, ...]:
    """四个及以上残基编号连续等距时，返回那一段。

    步长为 1 的区间不算：那可能只是老实列出的一段序列。螺旋上每隔几个残基挑
    一个时编号会呈等差，这更像按步长推断出来的，需要模型回到结构里逐条核对。
    """
    numbers: list[int] = []
    for text in residues:
        match = re.fullmatch(r"[A-Z]([0-9]+)[A-Z]?", str(text or "").strip().upper())
        if match:
            numbers.append(int(match.group(1)))
    ordered = sorted(set(numbers))
    for start in range(len(ordered) - 3):
        window = ordered[start : start + 4]
        steps = {right - left for left, right in zip(window, window[1:])}
        if len(steps) == 1:
            step = next(iter(steps))
            if 1 < step <= 8:
                return tuple(window)
    return ()


def _validate_prior(payload: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    allowed = {"overview", "pockets"}
    extra = sorted(set(payload) - allowed)
    if extra:
        return {}, f"模型返回了多余字段：{'、'.join(extra)}"
    overview = payload.get("overview")
    if not isinstance(overview, str) or not overview.strip():
        return {}, "模型没有给出 overview，或者它不是非空字符串"
    if len(overview) > MAX_OVERVIEW_CHARS:
        return {}, (
            f"模型给出的 overview 有 {len(overview)} 字，"
            f"超过 {MAX_OVERVIEW_CHARS} 字上限"
        )
    raw_pockets = payload.get("pockets")
    if not isinstance(raw_pockets, list):
        return {}, "模型的 pockets 不是列表"
    if len(raw_pockets) > MAX_PRIOR_POCKETS:
        return {}, f"模型列了 {len(raw_pockets)} 个口袋，超过 {MAX_PRIOR_POCKETS} 个上限"

    pockets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_pockets, start=1):
        if not isinstance(raw, Mapping):
            return {}, f"模型第 {index} 个口袋不是对象"
        extra = sorted(set(raw) - PRIOR_POCKET_FIELDS)
        if extra:
            return {}, f"模型第 {index} 个口袋有多余字段：{'、'.join(extra)}"
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            return {}, f"模型第 {index} 个口袋没有 name"
        normalized = _name_key(name)
        if normalized in seen:
            return {}, f"模型给两个口袋用了同一个名字：{name}"
        seen.add(normalized)
        confidence = raw.get("confidence")
        if confidence not in CONFIDENCE_LEVELS:
            return {}, f"模型第 {index} 个口袋的 confidence 不是 high / medium / low"
        residues = raw.get("key_residues")
        if not isinstance(residues, list):
            return {}, f"模型第 {index} 个口袋的 key_residues 不是列表"
        if len(residues) > MAX_KEY_RESIDUES:
            return {}, (
                f"模型第 {index} 个口袋给了 {len(residues)} 个关键残基，"
                f"超过 {MAX_KEY_RESIDUES} 个上限"
            )
        cleaned: list[str] = []
        for residue in residues:
            text = str(residue or "").strip().upper()
            if not RESIDUE_PATTERN.fullmatch(text):
                return {}, f"模型第 {index} 个口袋的关键残基格式不对：{residue}"
            if text not in cleaned:
                cleaned.append(text)
        spaced = _evenly_spaced_numbers(cleaned)
        if spaced:
            return {}, (
                f"模型第 {index} 个口袋的关键残基编号等距排列（"
                f"{'、'.join(str(value) for value in spaced)}）；"
                "这像是按步长推断出来的，请只保留能逐条对照结构或文献的残基"
            )
        note = raw.get("overview", "")
        if not isinstance(note, str):
            return {}, f"模型第 {index} 个口袋的 overview 不是字符串"
        if len(note.strip()) > MAX_POCKET_OVERVIEW_CHARS:
            return {}, (
                f"模型第 {index} 个口袋的 overview 有 {len(note.strip())} 字，"
                f"超过 {MAX_POCKET_OVERVIEW_CHARS} 字上限"
            )
        basis, problem = _optional_text(
            raw.get("structural_basis"),
            f"模型第 {index} 个口袋的 structural_basis",
            MAX_BASIS_CHARS,
        )
        if problem:
            return {}, problem
        group, problem = _optional_text(
            raw.get("group_preference"),
            f"模型第 {index} 个口袋的 group_preference",
            MAX_GROUP_CHARS,
        )
        if problem:
            return {}, problem
        other, problem = _optional_text(
            raw.get("other_information"),
            f"模型第 {index} 个口袋的 other_information",
            MAX_OTHER_CHARS,
        )
        if problem:
            return {}, problem
        pockets.append(
            {
                "name": name.strip(),
                "confidence": confidence,
                "structural_basis": basis,
                "group_preference": group,
                "key_residues": cleaned,
                "overview": note.strip(),
                "other_information": other,
            }
        )
    return {"overview": overview.strip(), "pockets": pockets}, ""


def _cell(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split()).replace("|", "／")
    if not text:
        return "—"
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _pocket_basis(pocket: Mapping[str, Any]) -> str:
    confidence = str(pocket.get("confidence") or "").strip() or "未定"
    basis = str(pocket.get("structural_basis") or "").strip()
    prefix = f"模型先验（inference，{confidence}）"
    return f"{prefix}：{basis}" if basis else prefix


def _pocket_feature(pocket: Mapping[str, Any]) -> str:
    residues = "、".join(str(item) for item in pocket.get("key_residues") or [])
    note = str(pocket.get("overview") or "").strip()
    return "；".join(item for item in (residues, note) if item) or "—"


def _render(
    *,
    accession: str,
    model: str,
    prior: Mapping[str, Any],
    handle: str,
    notes: list[str],
) -> str:
    pockets = list(prior.get("pockets") or [])
    lines = [
        f"靶点 UniProt {accession} 的口袋情报已登记为 {handle}。",
        f"来源：模型先验（{model or '未知模型'}）；共 {len(pockets)} 处口袋。",
    ]
    if prior.get("overview"):
        lines.append(f"总说明：{prior.get('overview')}")
    if pockets:
        lines.append("| 位点 | 结构依据 | 组别偏好 | 关键残基 / 特点 | 其他信息 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for pocket in pockets:
            lines.append(
                "| "
                + " | ".join(
                    [
                        _cell(pocket.get("name"), 80),
                        _cell(_pocket_basis(pocket), 200),
                        _cell(pocket.get("group_preference"), 80),
                        _cell(_pocket_feature(pocket), 300),
                        _cell(pocket.get("other_information"), 300),
                    ]
                )
                + " |"
            )
    else:
        lines.append("模型没有列出任何口袋。")
    lines.append(
        "表中的结构依据与残基都来自模型先验（inference），不能当成实验事实；"
        "本工具不登记正式口袋。"
    )
    lines.extend(notes)
    return "\n".join(lines)


class SearchPocketInformationTool(Tool):
    spec = ToolSpec(
        name="search_pocket_information",
        description=(
            "这个靶点有哪些已知的口袋，哪些残基在口袋里？\n"
            "输入：target 填 UniProt 编号。\n"
            "输出：口袋情报 artifact，以及一张按位点、结构依据、组别偏好、"
            "关键残基与特点、其他信息分列的口袋表。模型只列能容纳配体或表位的"
            "封闭或半封闭腔；界面与残基带写进对应口袋的特点。\n"
            "边界：只使用模型先验；所有条目的证据类别都是 inference，"
            "不查数据库、不登记正式口袋；模型不可用或输出不合规时直接失败。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "UniProt 编号，例如 P00533；来自 target_lookup",
                }
            },
            "required": ["target"],
            "additionalProperties": False,
        },
    )
    primary_argument = "target"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output=(
                    "内核装配问题：search_pocket_information 需要一个会话登记表，"
                    "但这次调用没有拿到。"
                ),
                failed=True,
            )
        try:
            accession = uniprot.normalize_accession(str(arguments.get("target") or ""))
        except ValueError as error:
            return ToolResult(output=str(error), failed=True)

        model = local_llm.model_name()
        prompt = _prior_prompt(accession)
        payload = local_llm.complete_json(
            prompt,
            schema_hint=PRIOR_SCHEMA,
            # 列出全部口袋后响应常在 20～40 秒，30 秒默认值会擦边超时
            timeout=60.0,
        )
        if payload is None:
            return ToolResult(
                output=(
                    "本地模型没有返回可解析的 JSON。这个工具只使用模型先验，"
                    "模型不可用时没有替代答案。"
                    f"端点：{local_llm.endpoint()}；模型：{model or '未配置'}。"
                    "检查 connection.toml 的地址、模型与密钥，或确认端点已启动。"
                ),
                failed=True,
            )
        validated, problem = _validate_prior(payload)
        if problem:
            retry = local_llm.complete_json(
                _prior_prompt(accession, correction=problem),
                schema_hint=PRIOR_SCHEMA,
                timeout=60.0,
            )
            if retry is None:
                return ToolResult(
                    output=(
                        f"模型先验不合规：{problem}；"
                        "带着校验原因重问一次也没有得到可解析的 JSON。"
                    ),
                    failed=True,
                )
            validated, problem = _validate_prior(retry)
        if problem:
            return ToolResult(output=f"模型先验不合规：{problem}", failed=True)
        prior = {
            "model": model,
            "prompt_version": PROMPT_VERSION,
            **validated,
        }
        artifact = {
            "schema_version": 2,
            "target": {"uniprot": accession},
            "prior": prior,
        }
        params = {
            "schema_version": 2,
            "target": accession,
            "content": fingerprint_parts([prior], length=12),
            "model": model,
            "prompt_version": PROMPT_VERSION,
            "requested_at": datetime.now().isoformat(timespec="microseconds"),
        }
        try:
            target, reused = products.content_dir(
                pocket_intel_dir(),
                f"{accession}-pocket-intel",
                params,
                (POCKET_FILE, products.PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(
                output=f"口袋情报产物目录失败（{type(error).__name__}：{error}）",
                failed=True,
            )

        if not reused:
            try:
                products.write_json_atomic(target / POCKET_FILE, artifact)
                products.write_json_atomic(target / products.PARAMS_FILE, params)
            except OSError as error:
                return ToolResult(
                    output=f"写口袋情报失败（{type(error).__name__}：{error}）",
                    failed=True,
                )
        fingerprint = fingerprint_path(target)
        existing = ledger.find(
            kind="artifact", fingerprint=fingerprint, include_archived=True
        )
        entry = next(
            (
                item
                for item in existing
                if str(item.meta.get("kind") or "") == "pocket_intel"
            ),
            None,
        )
        if entry is None:
            entry = ledger.add(
                "artifact",
                path=target,
                summary=(
                    f"口袋先验 · {accession} · "
                    f"{len(prior.get('pockets') or [])} 处口袋"
                ),
                fingerprint=fingerprint,
                meta={
                    "kind": "pocket_intel",
                    "stage": "research",
                    "target": accession,
                    "source": "prior",
                    "model": model,
                    "prompt_version": PROMPT_VERSION,
                    "prior_count": len(prior.get("pockets") or []),
                },
                link_current_receptor=False,
            )

        notes: list[str] = []
        if reused:
            notes.append("登记表里已有同一份模型先验，未重复写盘。")

        return ToolResult(
            output=_render(
                accession=accession,
                model=model,
                prior=prior,
                handle=str(entry.handle),
                notes=notes,
            ),
            meta={
                "handle": str(entry.handle),
                "target": accession,
                "source": "prior",
                "prior_count": len(prior.get("pockets") or []),
                "model": model,
                "prompt_version": PROMPT_VERSION,
                "file": str(target),
            },
        )


def domain_tools() -> list[Tool]:
    return [SearchPocketInformationTool()]
