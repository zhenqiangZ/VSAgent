"""构效关系：骨架分组、共同子结构、匹配分子对、类似物枚举、实验回填。

这一层回答的是「下一轮该改哪里」：哪些分子属于同一个骨架（先看骨架再看单个分子）、
这批命中共有的子结构是什么（最大共同子结构）、
哪一对只差一个基团而活性差了多少（匹配分子对，SAR 里最硬的证据）、把骨架与替换基团
重新组合能生出哪些没测过的分子、以及用户测完回来怎么把数据接上。

**五个工具的输入都带分数或结构，不重新打分。** 分数从候选表来（`rank_candidates`
的产物），结构与 R 基用 RDKit 拆；这一层不做预测，只做整理与组合。

**实验数据是唯一收路径的地方之一。** `record_assay` 要读用户手里的 CSV——那是模型编不
出来的东西。其余四个仍只收 handle。
"""

from __future__ import annotations

import asyncio
import csv
import io
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from vsagent.core.agent.state.ledger import (
    ArtifactHandle,
    LigandSetHandle,
    SessionLedger,
    expect_handle,
    fingerprint_path,
)
from ...models import TaskState
from ..tools import Tool, ToolError, ToolResult, ToolSpec
from . import export, ligand, products
from .chemistry import CHEM_TOOL_DESCRIPTION_NOTE, require_chem

__all__ = [
    "CommonFeaturesTool",
    "EnumerateAnalogsTool",
    "MatchedPairsTool",
    "RecordAssayTool",
    "ScaffoldAnalysisTool",
    "domain_tools",
    "sar_dir",
]

SAR_DIR = "sar"
MANIFEST_FILE = "manifest.json"
PARAMS_FILE = products.PARAMS_FILE
MAX_TOP = 200
MAX_MOLECULES = 5000
MAX_ANALOGS = 2000
ACYCLIC = "acyclic"


def sar_dir() -> Path:
    """SAR 产物的根。测试替换它，避免写用户家目录。"""
    return Path.home() / ".vsagent" / SAR_DIR


# ---------------------------------------------------------------------------
# 读来源
# ---------------------------------------------------------------------------
def _candidate_rows(entry: Any) -> tuple[list[dict[str, Any]], str, bool]:
    """候选表 → `([{id,name,smiles,score}], 分数列名, 是否越高越好)`。"""
    meta = dict(entry.meta or {})
    column = str(meta.get("score_column") or "")
    payload = products.read_json(Path(str(entry.path)) / "candidates.json")
    rows = payload.get("rows") or []
    if not column:
        # 合并后的候选表没有单一分数列：用共识名次，越低越好。
        column = "consensus_rank"
        records = [
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "smiles": str(item.get("smiles") or ""),
                "score": float(item.get("consensus_rank") or 0.0),
            }
            for item in rows
        ]
        return records, column, False
    records = [
        {
            "id": str(item.get("id") or ""),
            "name": str(item.get("name") or ""),
            "smiles": str(item.get("smiles") or ""),
            "score": float((item.get("scores") or {}).get(column) or 0.0),
        }
        for item in rows
        if (item.get("scores") or {}).get(column) is not None
    ]
    return records, column, bool(meta.get("higher_is_better", True))


def _ligandset_rows(entry: Any) -> list[dict[str, Any]]:
    """配体集 → `[{id,name,smiles,score}]`，`score` 取这一行的 **pChEMBL**。

    原先这里把 `score` 固定写成 0.0，理由是「配体集没有分数」。但 `chembl(action=actives)`
    与 `build_reference_set` 的产物每一行都带 `pchembl_value`，扔掉它之后
    `matched_pairs` 从配体集取对子时两侧都是 0，活性差恒为 0，全被 `min_delta`
    滤掉——返回「没有对子」，看上去像这个库没有匹配对，实际是活性列被扔了。
    方向与 `_rows_of` 对配体集返回的 `higher_is_better=True` 一致：pChEMBL 越大越强。

    没有这一列（用户自己导的库）时仍写 0.0：那不是「活性为零」，只是「没有活性数据」，
    下游 `min_delta` 会把它全部滤掉，与没有分数的语义相同。
    """
    table = _ligand_table(entry)
    rows: list[dict[str, Any]] = []
    for index, row in enumerate(table, start=1):
        smiles = str(row.get("smiles") or "").strip()
        if not smiles:
            continue
        identifier = str(row.get("id") or row.get("molecule_chembl_id") or "").strip()
        identifier = identifier or f"LIG-{index:04d}"
        name = str(row.get("name") or row.get("molecule_pref_name") or "").strip()
        score = 0.0
        raw = row.get("pchembl_value")
        if raw is not None and str(raw).strip():
            try:
                score = float(str(raw))
            except ValueError:
                score = 0.0
        rows.append(
            {"id": identifier, "name": name or identifier, "smiles": smiles, "score": score}
        )
    return rows


def _ligand_table(entry: Any) -> list[dict[str, str]]:
    """配体集的原始行。两种布局：产物目录里的 `ligands.csv`，或直接是 CSV 文件。

    **按列名读，不按列位置**：`import_ligandset` 写的是 `id` / `name`，
    `chembl(action=actives)` 写的是 `molecule_chembl_id` / `molecule_pref_name`，
    两套名字在 `_ligandset_rows` 里各自认。
    """
    path = Path(str(getattr(entry, "path", "") or ""))
    csv_path = path / ligand.CSV_FILE if path.is_dir() else path
    if not csv_path.is_file():
        raise ToolError(f"{entry.handle} 的配体表读不出来：{csv_path} 不是文件")
    try:
        with csv_path.open(encoding="utf-8-sig", newline="") as handle:
            return [dict(row) for row in csv.DictReader(handle)]
    except OSError as error:
        raise ToolError(f"读 {csv_path} 失败（{type(error).__name__}：{error}）") from error


def _rows_of(entry: Any) -> tuple[list[dict[str, Any]], str, bool]:
    """候选表与配体集都收：前者带分数，后者按出现顺序。"""
    kind = getattr(entry.handle, "kind", "")
    if kind == "artifact":
        return _candidate_rows(entry)
    return _ligandset_rows(entry), "", True


def _batch_members(entry: Any) -> list[str]:
    """一批候选的分子编号。配体集读 `ligands.csv`，候选表读 `candidates.json`。

    `record_assay` 的 `batch` 参数指向 `pick_diverse` 的产物（配体集），也可能指向
    一张候选表——两种都要能数出「这一批有几个」。
    """
    path = Path(str(getattr(entry, "path", "") or ""))
    if path.is_dir() and (path / "candidates.json").is_file():
        payload = products.read_json(path / "candidates.json")
        return [
            str(item.get("id") or "")
            for item in (payload.get("rows") or [])
            if isinstance(item, dict) and item.get("id")
        ]
    if path.is_dir() and (path / ligand.CSV_FILE).is_file():
        path = path / ligand.CSV_FILE
    if not path.is_file():
        raise ToolError(f"{entry.handle} 里没有可读的分子表：{path}")
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
    except OSError as error:
        raise ToolError(f"读 {path} 失败（{type(error).__name__}：{error}）") from error
    return [
        str(row.get("id") or row.get("molecule_chembl_id") or "").strip()
        for row in rows
        if str(row.get("id") or row.get("molecule_chembl_id") or "").strip()
    ]


def _batch_account(
    members: Sequence[str],
    received: dict[str, dict[str, Any]],
    hypothesis: Any,
) -> tuple[list[str], dict[str, Any]]:
    """这一批的账：挑出几个、实测几个、未测哪几个、达标几个、产出率多少。

    **分母取实测数**：合成失败进不了 `assay.csv`，没排上实验的还能补测，两者混在
    一起会把产出率压成一个与实验能力无关的数。未测清单每批都给，下一轮开头先看它。
    """
    seen = [molecule for molecule in members if molecule in received]
    missing = [molecule for molecule in members if molecule not in received]
    lines = [
        f"本批 {len(members)} 个：实测 {len(seen)}、未测 {len(missing)}"
        + (
            f"（{'、'.join(missing[:10])}{'……' if len(missing) > 10 else ''}）"
            if missing
            else ""
        )
    ]
    counts = {
        "batch": len(members),
        "tested": len(seen),
        "untested": len(missing),
        "pass": 0,
        "fail": 0,
        "unknown": 0,
    }
    parsed = parse_expected(hypothesis.expected) if hypothesis is not None else None
    if hypothesis is None:
        lines.append("达标数要按某条假设的预期判：这次没给 hypothesis，只报了分母。")
        return lines, counts
    if parsed is None:
        lines.append(
            f"预期里取不到阈值（{hypothesis.expected}），达标数算不出来。"
            "把预期写成「< 100 nM」这种形式，下一次回填就能算。"
        )
        return lines, counts
    op, threshold = parsed
    for molecule in seen:
        row = received[molecule]
        verdict = judge_measurement(
            float(row["value"]), str(row["qualifier"]), op, threshold
        )
        counts["pass" if verdict == "pass" else "fail" if verdict == "fail" else "unknown"] += 1
    lines.append(
        f"达标 {counts['pass']}、未达标 {counts['fail']}、判不了 {counts['unknown']}"
    )
    if seen:
        lines.append(f"产出率 {counts['pass']}/{len(seen)} = {counts['pass'] / len(seen):.0%}")
    return lines, counts


# ---------------------------------------------------------------------------
# 骨架
# ---------------------------------------------------------------------------
def scaffold_of(mol: Any, level: str) -> str:
    """Murcko 骨架。无环分子返回空串（调用方把它归成 `acyclic`）。"""
    from rdkit.Chem.Scaffolds import MurckoScaffold

    try:
        scaffold = MurckoScaffold.GetScaffoldForMol(mol)
        if level == "generic":
            scaffold = MurckoScaffold.MakeScaffoldGeneric(scaffold)
        return MurckoScaffold.MurckoScaffoldSmiles(mol=scaffold)
    except Exception:
        return ""


def _score_key(row: dict[str, Any], higher_is_better: bool) -> float:
    value = row.get("score")
    if not isinstance(value, (int, float)):
        return math.inf
    return -float(value) if higher_is_better else float(value)


def _render_scaffolds(handle: str, groups: Sequence[dict[str, Any]],
                      total: int, small: int, target: Path) -> str:
    lines = [f"骨架分组完成，登记为 {handle}。"]
    lines.append(f"{total} 个分子分成 {len(groups)} 个骨架组"
                 + (f"；另有 {small} 个分子属于小到不单列的组" if small else "") + "。")
    for index, group in enumerate(groups, start=1):
        label = group["scaffold"] or ACYCLIC
        lines.append(
            f"  {index}. {label}  ×{group['size']}  代表 {group['representative']['id']}"
        )
    lines.append(f"产物目录：{target}")
    lines.append("下一步：sar(action=enumerate, scaffold=..., group=...) 用这些骨架生成新分子。")
    return "\n".join(lines)


# MCS 的默认口径。8 个原子大约是「两个并环」的规模：更小的共同子结构在多数
# 分子之间都能找到，说明不了「这批有共同骨架」。
DEFAULT_MCS_ATOMS = 8
MAX_MCS_ATOMS = 50
DEFAULT_MCS_TIMEOUT = 10
MAX_MCS_TIMEOUT = 60
MAX_MCS_GROUPS = 20
MCS_MIN_GROUP = 3
"""组内至少这么多个分子才单独算一次：两个分子的 MCS 就是它们各自的公共部分，
在组里说「这组有共同骨架」没有意义。"""


class ScaffoldAnalysisTool(Tool):
    """按 Murcko 骨架把一批分子分组。"""

    spec = ToolSpec(
        name="scaffold_analysis",
        description=(
            "这批分子按骨架分成哪几组，跨组共有的子结构是什么？\n"
            "输入：source 填候选表或配体集；mode 选 groups（默认，按 Murcko 骨架分组）"
            "或 mcs（最大共同子结构，先组内、再跨组）。\n"
            "输出：groups 给每组的分子数与代表分子；mcs 给共同子结构与覆盖不到的分子及原因。\n"
            "边界：这是二维骨架，三维形状用 pose(action=contacts)；无环分子单独归到 acyclic，"
            "不混进别的组。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "候选表或配体集的 handle"},
                "mode": {
                    "type": "string",
                    "enum": ["groups", "mcs"],
                    "description": "groups 分组（默认）；mcs 找最大共同子结构",
                },
                "level": {
                    "type": "string",
                    "description": "groups 时用：murcko（默认，保留元素）/ generic（杂原子抹成碳）",
                },
                "min_size": {
                    "type": "integer",
                    "description": "groups 时用：小于它的组不单列，默认 2",
                },
                "min_atoms": {
                    "type": "integer",
                    "description": f"mcs 时用：共同子结构至少几个原子，默认 {DEFAULT_MCS_ATOMS}",
                },
                "timeout": {
                    "type": "integer",
                    "description": f"mcs 时用：每次最多算几秒，默认 {DEFAULT_MCS_TIMEOUT}",
                },
                "top": {
                    "type": "integer",
                    "description": f"最多列几组，groups 默认 20、mcs 默认 10，上限 {MAX_TOP}",
                },
                "name": {"type": "string", "description": "显示名，只影响产物目录名"},
            },
            "required": ["source"],
            "additionalProperties": False,
        },
    )
    primary_argument = "source"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：scaffold_analysis 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        mode = str(arguments.get("mode") or "groups").strip().lower()
        if mode == "mcs":
            return CommonFeaturesTool()._run_sync(arguments)
        if mode != "groups":
            return ToolResult(
                output=f"mode 只认 groups / mcs，收到 {mode!r}",
                failed=True,
            )
        raw = str(arguments.get("source") or "").strip()
        if not raw:
            return ToolResult(output="缺少参数 source。先 registry。", failed=True)
        try:
            entry = ledger.get(raw)
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        level = str(arguments.get("level") or "murcko").strip().lower()
        if level not in ("murcko", "generic"):
            return ToolResult(
                output=f"参数 level 只能是 murcko / generic（现在是 {level}）", failed=True
            )
        min_size = arguments.get("min_size", 2)
        top = arguments.get("top", 20)
        for name, value in (("min_size", min_size), ("top", top)):
            if isinstance(value, bool) or not isinstance(value, int):
                return ToolResult(output=f"参数 {name} 应当是整数", failed=True)
        if min_size < 1 or top < 1 or top > MAX_TOP:
            return ToolResult(
                output=f"min_size ≥ 1、top 在 1–{MAX_TOP} 之间（现在是 {min_size}/{top}）",
                failed=True,
            )

        try:
            require_chem()
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        try:
            rows, column, higher = _rows_of(entry)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        rows = [row for row in rows[:MAX_MOLECULES] if row["smiles"]]
        if not rows:
            return ToolResult(output=f"{entry.handle} 里没有带结构的分子。", failed=True)

        from rdkit import Chem, rdBase

        groups: dict[str, list[dict[str, Any]]] = {}
        with rdBase.BlockLogs():
            for row in rows:
                mol = Chem.MolFromSmiles(row["smiles"])
                if mol is None:
                    continue
                scaffold = scaffold_of(mol, level) or ACYCLIC
                groups.setdefault(scaffold, []).append(row)
        if not groups:
            return ToolResult(output="一条都解析不了，分不出骨架。", failed=True)

        ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
        listed: list[dict[str, Any]] = []
        small = 0
        for scaffold, members in ordered:
            if len(members) < min_size:
                small += len(members)
                continue
            if len(listed) >= top:
                small += len(members)
                continue
            representative = min(members, key=lambda row: _score_key(row, higher))
            listed.append(
                {
                    "scaffold": "" if scaffold == ACYCLIC else scaffold,
                    "size": len(members),
                    "representative": representative,
                    "members": [row["id"] for row in members],
                }
            )

        params = {
            "source": str(entry.handle),
            "level": level,
            "min_size": min_size,
            "top": top,
            "score_column": column,
        }
        stem = str(arguments.get("name") or "scaffolds")
        try:
            target, reused = products.content_dir(
                sar_dir() / "scaffolds", stem, params, (MANIFEST_FILE, PARAMS_FILE)
            )
        except OSError as error:
            return ToolResult(output=f"建产物目录失败：{error}", failed=True)

        if reused:
            existing = ledger.find(
                kind="artifact", fingerprint=fingerprint_path(target), include_archived=True
            )
            for candidate in existing:
                if str((candidate.meta or {}).get("kind") or "") == "scaffolds":
                    cached = list((candidate.meta or {}).get("groups") or [])
                    return ToolResult(
                        output=_render_scaffolds(
                            str(candidate.handle), cached,
                            int((candidate.meta or {}).get("total") or 0),
                            int((candidate.meta or {}).get("small") or 0), target,
                        ),
                        meta={"handle": str(candidate.handle), "reused": True},
                    )

        payload = {
            "kind": "scaffolds",
            "source": str(entry.handle),
            "level": level,
            "score_column": column,
            "total": len(rows),
            "small": small,
            "groups": listed,
        }
        try:
            products.write_json_atomic(target / MANIFEST_FILE, payload)
            # 最后写：缺它说明上一次写在中间崩了，不能当完整产物复用。
            products.write_json_atomic(target / PARAMS_FILE, params)
        except OSError as error:
            return ToolResult(output=f"写产物失败：{error}", failed=True)

        fingerprint = fingerprint_path(target)
        handle = ""
        existing = ledger.find(kind="artifact", fingerprint=fingerprint, include_archived=True)
        for candidate in existing:
            if str((candidate.meta or {}).get("kind") or "") == "scaffolds":
                handle = str(candidate.handle)
                break
        if not handle:
            registered = ledger.add(
                "artifact",
                path=target,
                summary=f"骨架分组 · {len(listed)} 组 · {len(rows)} 个分子",
                fingerprint=fingerprint,
                parents=[entry.handle],
                meta={
                    "kind": "scaffolds",
                    "stage": "scaffolds",
                    "tool": "scaffold_analysis",
                    "source": str(entry.handle),
                    "level": level,
                    "score_column": column,
                    "total": len(rows),
                    "small": small,
                    "groups": listed,
                    "file": MANIFEST_FILE,
                },
            )
            handle = str(registered.handle)

        return ToolResult(
            output=_render_scaffolds(handle, listed, len(rows), small, target),
            meta={"handle": handle, "groups": len(listed), "small": small, "reused": False},
        )


# ---------------------------------------------------------------------------
# 匹配分子对
# ---------------------------------------------------------------------------
def _fragments(smiles: str, max_cut: int) -> list[tuple[str, str]]:
    """切一条非环单键，返回 `[(核心, 变体)]`，两边都带 `[*:1]` 连接点。

    **不用 `rdMMPA.FragmentMol`**：它按「最多切几刀」组织结果，`maxCuts=1` 时返回的是
    `('', '左手[*:1].右手[*:1]')`——核心是空的，两半都塞在 chains 里，还得再猜哪半是
    哪半。这里的判据是「切一刀之后较大的那半是核心，较小的那半是变体」，与匹配分子对
    的定义一致，也不需要去解释它的返回约定。

    `max_cut` 是**变体的重原子数上限**：一个只剩 2 个原子的取代基换来换去，SAR 上说明
    不了什么，而它会让对子数量爆炸。
    """
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return []
    ring_bonds: set[int] = set()
    for ring in mol.GetRingInfo().AtomRings():
        for index in range(len(ring)):
            bond = mol.GetBondBetweenAtoms(ring[index], ring[(index + 1) % len(ring)])
            if bond is not None:
                ring_bonds.add(bond.GetIdx())

    out: list[tuple[str, str]] = []
    for bond in mol.GetBonds():
        if bond.GetIdx() in ring_bonds or bond.GetIsAromatic():
            continue
        try:
            cut = Chem.FragmentOnBonds(
                mol, [bond.GetIdx()], addDummies=True, dummyLabels=[(1, 1)]
            )
            pieces = Chem.GetMolFrags(cut, asMols=True, sanitizeFrags=True)
        except Exception:
            continue
        if len(pieces) != 2:
            continue
        pieces = sorted(pieces, key=lambda item: item.GetNumHeavyAtoms())
        variant, core = pieces
        if variant.GetNumHeavyAtoms() > max_cut:
            continue
        out.append((Chem.MolToSmiles(core), Chem.MolToSmiles(variant)))
    return out


def _render_mmp(handle: str, pairs: Sequence[dict[str, Any]], scanned: int,
                target: Path, column: str) -> str:
    lines = [f"匹配分子对完成，登记为 {handle}。"]
    if not pairs:
        lines.append(
            f"{scanned} 个分子里没有找到「共用同一个骨架、只差一个基团」的对子。"
            "要么库太小，要么分子之间差异太大——这时该先做骨架分组看整体。"
        )
        lines.append(f"产物目录：{target}")
        return "\n".join(lines)
    lines.append(f"{scanned} 个分子里找到 {len(pairs)} 对（分数列 {column}）。")
    for pair in pairs[:10]:
        sign = "+" if pair["delta"] > 0 else ""
        lines.append(
            f"  {pair['better']['id']} 优于 {pair['worse']['id']}  {sign}{pair['delta']:.2f}"
        )
        lines.append(f"    共同骨架：{pair['core']}")
        lines.append(f"    变体：{pair['better']['chain']} ↔ {pair['worse']['chain']}")
    if len(pairs) > 10:
        lines.append(f"  ……另有 {len(pairs) - 10} 对未显示（top 可调大）")
    lines.append(f"产物目录：{target}")
    lines.append("用途：同一骨架下只改一个基团，活性差多少——这是最硬的构效证据。")
    return "\n".join(lines)


def _mcs(mols: Sequence[Any], *, timeout: int) -> tuple[str, int, bool]:
    """跑一次最大共同子结构。返回 `(SMARTS, 原子数, 是否超时)`。

    `ringMatchesRingOnly` 与 `completeRingsOnly` 一起打开：关掉的话一条链可以
    「匹配」进一个环，得到的 SMARTS 在三维上不是同一块形状。
    """
    from rdkit.Chem import rdFMCS

    if len(mols) < 2:
        return "", 0, False
    result = rdFMCS.FindMCS(
        list(mols),
        timeout=timeout,
        atomCompare=rdFMCS.AtomCompare.CompareElements,
        bondCompare=rdFMCS.BondCompare.CompareOrder,
        ringMatchesRingOnly=True,
        completeRingsOnly=True,
    )
    if result.canceled:
        return "", int(result.numAtoms or 0), True
    return str(result.smartsString or ""), int(result.numAtoms or 0), False


def _mcs_coverage(mols: Sequence[Any], pattern: Any) -> int:
    """有多少个分子含这个子结构。`pattern` 为 `None` 时返回 0。"""
    if pattern is None:
        return 0
    return sum(1 for mol in mols if mol.HasSubstructMatch(pattern))


def _short_smarts(smarts: str, limit: int = 120) -> str:
    return smarts if len(smarts) <= limit else smarts[: limit - 1] + "…"


class CommonFeaturesTool(Tool):
    """一批命中里共有的子结构。"""

    spec = ToolSpec(
        name="common_features",
        description=(
            "找一批分子**共有的子结构**（最大共同子结构，MCS）：先按 Murcko 骨架分组，"
            "组内算一次、跨组再算一次，回答「这批 hit 的共同骨架是什么」。"
            + CHEM_TOOL_DESCRIPTION_NOTE
            + "\n"
            "这是**二维**共同子结构，不是三维形状：形状与位姿的共性用 "
            "`pose(action=contacts)` 与 `pose(action=alternatives)`。\n"
            "覆盖不到的分子要列出来并写原因（无环、解析失败）——只报覆盖数会把"
            "「这批其实分成两半」读成「它们都一样」。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "候选表或配体集的 handle"},
                "min_atoms": {
                    "type": "integer",
                    "description": f"共同子结构至少几个原子，默认 {DEFAULT_MCS_ATOMS}",
                },
                "timeout": {
                    "type": "integer",
                    "description": f"每次 MCS 最多算几秒，默认 {DEFAULT_MCS_TIMEOUT}",
                },
                "top": {
                    "type": "integer",
                    "description": f"最多列几组，默认 10，上限 {MAX_MCS_GROUPS}",
                },
            },
            "required": ["source"],
            "additionalProperties": False,
        },
    )
    primary_argument = "source"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：common_features 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        raw = str(arguments.get("source") or "").strip()
        if not raw:
            return ToolResult(output="缺少参数 source。先 registry。", failed=True)
        try:
            entry = ledger.get(raw)
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        min_atoms = arguments.get("min_atoms", DEFAULT_MCS_ATOMS)
        timeout = arguments.get("timeout", DEFAULT_MCS_TIMEOUT)
        top = arguments.get("top", 10)
        for name, value in (("min_atoms", min_atoms), ("timeout", timeout), ("top", top)):
            if isinstance(value, bool) or not isinstance(value, int):
                return ToolResult(output=f"参数 {name} 应当是整数", failed=True)
        if not 2 <= min_atoms <= MAX_MCS_ATOMS:
            return ToolResult(
                output=f"min_atoms 2–{MAX_MCS_ATOMS}（现在是 {min_atoms}）", failed=True
            )
        if not 1 <= timeout <= MAX_MCS_TIMEOUT:
            return ToolResult(
                output=f"timeout 1–{MAX_MCS_TIMEOUT} 秒（现在是 {timeout}）", failed=True
            )
        if not 1 <= top <= MAX_MCS_GROUPS:
            return ToolResult(
                output=f"top 1–{MAX_MCS_GROUPS}（现在是 {top}）", failed=True
            )

        try:
            require_chem()
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        try:
            rows, _column, _higher = _rows_of(entry)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        rows = [row for row in rows[:MAX_MOLECULES] if row["smiles"]]
        if not rows:
            return ToolResult(output=f"{entry.handle} 里没有带结构的分子。", failed=True)

        from rdkit import Chem, rdBase

        groups: dict[str, list[tuple[dict[str, Any], Any]]] = {}
        acyclic: list[dict[str, Any]] = []
        broken: list[dict[str, Any]] = []
        with rdBase.BlockLogs():
            for row in rows:
                mol = Chem.MolFromSmiles(row["smiles"])
                if mol is None:
                    broken.append(row)
                    continue
                scaffold = scaffold_of(mol, "murcko")
                if not scaffold:
                    acyclic.append(row)
                    continue
                groups.setdefault(scaffold, []).append((row, mol))

        if not groups:
            return ToolResult(
                output=(
                    f"{len(rows)} 个分子里没有一个带环的骨架，算不了共同子结构。"
                    "无环分子之间没有可比的骨架，换一批有环的库再来。"
                ),
                failed=True,
            )

        ring_items = [item for members in groups.values() for item in members]
        ring_mols = [mol for _row, mol in ring_items]
        smarts, atoms, canceled = _mcs(ring_mols, timeout=timeout)
        pattern = Chem.MolFromSmarts(smarts) if smarts else None
        covered = _mcs_coverage(ring_mols, pattern)
        missed = [
            row["id"]
            for row, mol in ring_items
            if pattern is not None and not mol.HasSubstructMatch(pattern)
        ]

        lines = [
            f"{len(rows)} 个分子：有环 {len(ring_mols)} 个、无环 {len(acyclic)} 个、"
            f"解析失败 {len(broken)} 个。"
        ]
        if canceled:
            lines.append(
                f"全局 MCS 在 {timeout} 秒内没算完（分子太多或差异太大），下面只给分组的结果。"
            )
        elif pattern is not None and atoms >= min_atoms:
            lines.append(
                f"全局共同子结构：{atoms} 个原子，覆盖 {covered}/{len(ring_mols)} 个"
                f"（{covered / len(ring_mols):.0%}）。"
            )
            lines.append(f"  SMARTS {_short_smarts(smarts)}")
        else:
            lines.append(
                f"全局没有达到 {min_atoms} 个原子的共同子结构"
                + (f"（最大只有 {atoms} 个原子）" if atoms else "")
                + "：这批分子的骨架并不统一，按分组看更合适。"
            )

        ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
        lines.append("")
        lines.append(f"分组（组内 ≥{MCS_MIN_GROUP} 个；按成员数排）")
        listed = 0
        for scaffold, members in ordered:
            if len(members) < MCS_MIN_GROUP:
                continue
            if listed >= top:
                break
            listed += 1
            group_mols = [mol for _row, mol in members]
            group_smarts, group_atoms, group_canceled = _mcs(
                group_mols, timeout=timeout
            )
            if group_canceled:
                lines.append(f"- {scaffold} ×{len(members)}：{timeout} 秒内没算完")
                continue
            if not group_smarts or group_atoms < min_atoms:
                lines.append(
                    f"- {scaffold} ×{len(members)}：共同部分只有 {group_atoms} 个原子"
                    f"（<{min_atoms}）"
                )
                continue
            group_pattern = Chem.MolFromSmarts(group_smarts)
            lines.append(
                f"- {scaffold} ×{len(members)}：{group_atoms} 个原子，"
                f"覆盖 {_mcs_coverage(group_mols, group_pattern)}"
            )
            lines.append(f"  SMARTS {_short_smarts(group_smarts)}")
        if not listed:
            lines.append(f"- 没有一个组到 {MCS_MIN_GROUP} 个分子")

        if missed:
            shown = "、".join(missed[:10]) + ("……" if len(missed) > 10 else "")
            lines.append("")
            lines.append(
                f"不含全局共同子结构的 {len(missed)} 个：{shown}。"
                "它们要么是另一个化学型，要么是这批里的离群分子——先看它们落在哪个骨架组。"
            )
        if acyclic:
            shown = "、".join(row["id"] for row in acyclic[:10]) + (
                "……" if len(acyclic) > 10 else ""
            )
            lines.append(f"无环的 {len(acyclic)} 个（没有骨架，不参与分组）：{shown}")
        if broken:
            shown = "、".join(row["id"] for row in broken[:10]) + (
                "……" if len(broken) > 10 else ""
            )
            lines.append(f"解析失败的 {len(broken)} 个：{shown}")

        return ToolResult(
            output="\n".join(lines),
            meta={
                "source": str(entry.handle),
                "molecules": len(rows),
                "ring": len(ring_mols),
                "acyclic": len(acyclic),
                "broken": len(broken),
                "smarts": smarts,
                "atoms": atoms,
                "covered": covered,
                "groups": listed,
                "canceled": canceled,
            },
        )


class MatchedPairsTool(Tool):
    """找「只差一个基团、活性差多少」的分子对。"""

    spec = ToolSpec(
        name="matched_pairs",
        description=(
            "同一骨架上只改一处基团，活性差多少？\n"
            "输入：source 填候选表或配体集；min_delta 过滤噪声级的差别；max_cut 控制切分大小。\n"
            "输出：匹配分子对，带两侧的分数与差值；分数方向按来源自动取。\n"
            "边界：只做单侧切分，一次切一刀；双侧切出来的对子证据力弱得多；没有对子时返回空并说明，不勉强凑数。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "带分数的候选表 handle"},
                "max_cut": {
                    "type": "integer",
                    "description": "单侧最多切几个键，默认 10（切得越多越慢）",
                },
                "min_delta": {"type": "number", "description": "分数变化下限，默认 0.5"},
                "top": {"type": "integer", "description": f"最多列几对，默认 50，上限 {MAX_TOP}"},
                "name": {"type": "string", "description": "显示名，只影响产物目录名"},
            },
            "required": ["source"],
            "additionalProperties": False,
        },
    )
    primary_argument = "source"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：matched_pairs 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        raw = str(arguments.get("source") or "").strip()
        if not raw:
            return ToolResult(output="缺少参数 source。先 registry。", failed=True)
        try:
            entry = ledger.get(raw)
            expect_handle(entry, ArtifactHandle, "source")
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        max_cut = arguments.get("max_cut", 10)
        top = arguments.get("top", 50)
        min_delta = arguments.get("min_delta", 0.5)
        for name, value in (("max_cut", max_cut), ("top", top)):
            if isinstance(value, bool) or not isinstance(value, int):
                return ToolResult(output=f"参数 {name} 应当是整数", failed=True)
        if isinstance(min_delta, bool) or not isinstance(min_delta, (int, float)):
            return ToolResult(output="参数 min_delta 应当是数", failed=True)
        if not 1 <= max_cut <= 30 or not 1 <= top <= MAX_TOP or min_delta < 0:
            return ToolResult(
                output=f"max_cut 1–30、top 1–{MAX_TOP}、min_delta ≥ 0（现在是 "
                f"{max_cut}/{top}/{min_delta:g}）",
                failed=True,
            )

        try:
            require_chem()
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        try:
            rows, column, higher = _candidate_rows(entry)
        except Exception as error:
            return ToolResult(
                output=f"{entry.handle} 不是候选表（读不到分数与结构）：{error}", failed=True
            )
        rows = [row for row in rows[:MAX_MOLECULES] if row["smiles"]]
        if len(rows) < 2:
            return ToolResult(output=f"{entry.handle} 里不足两个带结构的分子。", failed=True)

        # core → [(row, chain)]
        by_core: dict[str, list[tuple[dict[str, Any], str]]] = {}
        for row in rows:
            for core, chain in _fragments(row["smiles"], max_cut):
                by_core.setdefault(core, []).append((row, chain))

        seen: set[tuple[str, str, str]] = set()
        pairs: list[dict[str, Any]] = []
        for core, members in by_core.items():
            if len({row["id"] for row, _chain in members}) < 2:
                continue
            for index in range(len(members)):
                for other in range(index + 1, len(members)):
                    left, left_chain = members[index]
                    right, right_chain = members[other]
                    if left["id"] == right["id"] or left_chain == right_chain:
                        continue
                    key = tuple(sorted([left["id"], right["id"]])) + (core,)
                    if key in seen:
                        continue
                    seen.add(key)
                    # 定向：delta 恒为正，表示 better 比 worse 好多少。
                    # 分数**越高越好**时左边减右边；**越低越好**时反过来——
                    # 两种写反的后果一样：把差的那个说成更优，结论整个倒过来。
                    if higher:
                        delta = float(left["score"]) - float(right["score"])
                    else:
                        delta = float(right["score"]) - float(left["score"])
                    if abs(delta) < min_delta:
                        continue
                    better, worse = (left, right) if delta > 0 else (right, left)
                    better_chain = left_chain if delta > 0 else right_chain
                    worse_chain = right_chain if delta > 0 else left_chain
                    pairs.append(
                        {
                            "core": core,
                            "delta": round(abs(delta), 3),
                            "better": {"id": better["id"], "chain": better_chain,
                                       "score": better["score"]},
                            "worse": {"id": worse["id"], "chain": worse_chain,
                                      "score": worse["score"]},
                        }
                    )
        pairs.sort(key=lambda item: (-item["delta"], item["better"]["id"]))
        pairs = pairs[:top]

        params = {
            "source": str(entry.handle),
            "max_cut": max_cut,
            "min_delta": float(min_delta),
            "top": top,
            "score_column": column,
        }
        stem = str(arguments.get("name") or "mmp")
        try:
            target, reused = products.content_dir(
                sar_dir() / "mmp", stem, params, (MANIFEST_FILE, PARAMS_FILE)
            )
        except OSError as error:
            return ToolResult(output=f"建产物目录失败：{error}", failed=True)

        if reused:
            existing = ledger.find(
                kind="artifact", fingerprint=fingerprint_path(target), include_archived=True
            )
            for candidate in existing:
                if str((candidate.meta or {}).get("kind") or "") == "mmp":
                    cached = list((candidate.meta or {}).get("pairs") or [])
                    return ToolResult(
                        output=_render_mmp(str(candidate.handle), cached, len(rows), target, column),
                        meta={"handle": str(candidate.handle), "pairs": len(cached),
                              "reused": True},
                    )

        payload = {
            "kind": "mmp",
            "source": str(entry.handle),
            "score_column": column,
            "higher_is_better": higher,
            "scanned": len(rows),
            "pairs": pairs,
        }
        try:
            products.write_json_atomic(target / MANIFEST_FILE, payload)
            products.write_json_atomic(target / PARAMS_FILE, params)
        except OSError as error:
            return ToolResult(output=f"写产物失败：{error}", failed=True)

        fingerprint = fingerprint_path(target)
        handle = ""
        existing = ledger.find(kind="artifact", fingerprint=fingerprint, include_archived=True)
        for candidate in existing:
            if str((candidate.meta or {}).get("kind") or "") == "mmp":
                handle = str(candidate.handle)
                break
        if not handle:
            registered = ledger.add(
                "artifact",
                path=target,
                summary=f"匹配分子对 · {len(pairs)} 对 · 来自 {entry.handle}",
                fingerprint=fingerprint,
                parents=[entry.handle],
                meta={
                    "kind": "mmp",
                    "stage": "mmp",
                    "tool": "matched_pairs",
                    "score_column": column,
                    "higher_is_better": higher,
                    "scanned": len(rows),
                    "pairs": pairs,
                    "file": MANIFEST_FILE,
                },
            )
            handle = str(registered.handle)

        return ToolResult(
            output=_render_mmp(handle, pairs, len(rows), target, column),
            meta={"handle": handle, "pairs": len(pairs), "reused": False},
        )


# ---------------------------------------------------------------------------
# 类似物枚举
# ---------------------------------------------------------------------------
def _join(core_smiles: str, chain_smiles: str) -> str | None:
    """把带 `[*:1]` 的两段接起来：删掉两个虚原子、在它们的邻原子之间成键。

    不用 `ReplaceSubstructs`：它要求替换片段本身能当子结构查询匹配上，而 R 基常常只有
    两三个原子，稍微换个写法就匹配不到。直接改分子图反而稳，错了也能一眼看出是哪一步。
    """
    from rdkit import Chem

    core = Chem.MolFromSmiles(core_smiles)
    chain = Chem.MolFromSmiles(chain_smiles)
    if core is None or chain is None:
        return None
    combined = Chem.RWMol(Chem.CombineMols(core, chain))
    dummies = [
        atom.GetIdx() for atom in combined.GetAtoms()
        if atom.GetAtomicNum() == 0
    ]
    if len(dummies) != 2:
        return None
    left, right = dummies
    left_neighbors = [atom.GetIdx() for atom in combined.GetAtomWithIdx(left).GetNeighbors()]
    right_neighbors = [atom.GetIdx() for atom in combined.GetAtomWithIdx(right).GetNeighbors()]
    if len(left_neighbors) != 1 or len(right_neighbors) != 1:
        return None
    try:
        combined.AddBond(left_neighbors[0], right_neighbors[0], Chem.BondType.SINGLE)
    except Exception:
        return None
    for index in sorted(dummies, reverse=True):
        combined.RemoveAtom(index)
    mol = combined.GetMol()
    try:
        Chem.SanitizeMol(mol)
    except Exception:
        return None
    return Chem.MolToSmiles(mol)


def _render_analogs(handle: str, count: int, attempted: int, skipped: int,
                    target: Path) -> str:
    lines = [f"类似物枚举完成，登记为 {handle}。"]
    lines.append(f"尝试组合 {attempted} 个，生成 {count} 个合法且不重复的分子"
                 + (f"（跳过 {skipped} 个：与组内原有分子相同、化合价不合理或重复）"
                    if skipped else "") + "。")
    lines.append(f"产物目录：{target}")
    lines.append(f"下一步：prepare_ligands(ligands={handle}, confirm=true) 再精选。")
    return "\n".join(lines)


class EnumerateAnalogsTool(Tool):
    """把骨架与替换基团重新组合，生出一批没测过的分子。"""

    spec = ToolSpec(
        name="enumerate_analogs",
        description=(
            "这个骨架还能怎么改，能生出哪些分子？\n"
            "输入：scaffold 与 group 填 scaffold_analysis 的分组；max 控制个数；max_mw 与 max_logp 过滤性质。\n"
            "输出：新配体集，可直接进 prepare_ligands。\n"
            "边界：生成的分子没有算过活性，只是结构上成立；化合价不合理或重复的会跳过并计数。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "scaffold": {
                    "type": "string",
                    "description": "scaffold_analysis 的产物 handle",
                },
                "group": {
                    "type": "integer",
                    "description": "用第几组（从 1 开始，对应 scaffold_analysis 返回的序号）",
                },
                "max": {
                    "type": "integer",
                    "description": f"最多生成多少，默认 200，上限 {MAX_ANALOGS}",
                },
                "max_mw": {"type": "number", "description": "分子量上限；不给则不筛"},
                "max_logp": {"type": "number", "description": "logP 上限；不给则不筛"},
                "name": {"type": "string", "description": "显示名，只影响产物目录名"},
            },
            "required": ["scaffold", "group"],
            "additionalProperties": False,
        },
    )
    primary_argument = "scaffold"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：enumerate_analogs 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        raw = str(arguments.get("scaffold") or "").strip()
        if not raw:
            return ToolResult(
                output="缺少参数 scaffold。先跑 scaffold_analysis。", failed=True
            )
        try:
            entry = ledger.get(raw)
            expect_handle(entry, ArtifactHandle, "scaffold")
        except Exception as error:
            return ToolResult(output=str(error), failed=True)
        if str((entry.meta or {}).get("kind") or "") != "scaffolds":
            return ToolResult(
                output=f"{entry.handle} 不是骨架分组的产物（kind={(entry.meta or {}).get('kind')}）。",
                failed=True,
            )

        group = arguments.get("group")
        if isinstance(group, bool) or not isinstance(group, int):
            return ToolResult(output="参数 group 应当是整数（从 1 开始）", failed=True)
        groups = list((entry.meta or {}).get("groups") or [])
        if not 1 <= group <= len(groups):
            return ToolResult(
                output=f"group 要在 1–{len(groups)} 之间（现在是 {group}）", failed=True
            )
        chosen = groups[group - 1]

        limit = arguments.get("max", 200)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_ANALOGS:
            return ToolResult(
                output=f"参数 max 要在 1 到 {MAX_ANALOGS} 之间（现在是 {limit}）", failed=True
            )
        max_mw = arguments.get("max_mw")
        max_logp = arguments.get("max_logp")
        for name, value in (("max_mw", max_mw), ("max_logp", max_logp)):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float))
            ):
                return ToolResult(output=f"参数 {name} 应当是数", failed=True)

        try:
            require_chem()
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        from rdkit import Chem, rdBase
        from rdkit.Chem import Descriptors

        core_smiles = str(chosen.get("scaffold") or "")
        if not core_smiles:
            return ToolResult(
                output="这一组的骨架是 acyclic（无环），没有可枚举的核心。换一组。",
                failed=True,
            )
        # 用组内分子的片段重建「核心 + 连接点」与替换基团：骨架本身没有连接点，
        # 直接从原始分子上切出来更可靠。
        cores: list[str] = []
        chains: list[str] = []
        members = set(chosen.get("members") or [])
        source_rows, _column, _higher = _rows_of(ledger.get(str((entry.meta or {}).get("source") or "")))
        with rdBase.BlockLogs():
            for row in source_rows:
                if row["id"] not in members:
                    continue
                for core, chain in _fragments(row["smiles"], 10):
                    if not core or not chain:
                        continue
                    cores.append(core)
                    chains.append(chain)
        cores = sorted(set(cores))
        chains = sorted(set(chains))
        if not cores or not chains:
            return ToolResult(
                output="这一组的分子切不出「核心 + 基团」，换一组或降低 max_cut 的限制。",
                failed=True,
            )

        # 组内原有的分子不算「新类似物」：把它们原样吐回来只会挤占名额。
        from rdkit import Chem as _Chem

        seen: set[str] = set()
        for row in source_rows:
            if row["id"] in members and row["smiles"]:
                molecule = _Chem.MolFromSmiles(row["smiles"])
                if molecule is not None:
                    seen.add(_Chem.MolToSmiles(molecule))
        generated: list[dict[str, Any]] = []
        attempted = 0
        skipped = 0
        with rdBase.BlockLogs():
            for core in cores:
                for chain in chains:
                    if len(generated) >= limit:
                        break
                    attempted += 1
                    smiles = _join(core, chain)
                    if not smiles:
                        skipped += 1
                        continue
                    if smiles in seen:
                        skipped += 1
                        continue
                    mol = Chem.MolFromSmiles(smiles)
                    if mol is None:
                        skipped += 1
                        continue
                    if max_mw is not None and Descriptors.MolWt(mol) > float(max_mw):
                        skipped += 1
                        continue
                    if max_logp is not None and Descriptors.MolLogP(mol) > float(max_logp):
                        skipped += 1
                        continue
                    seen.add(smiles)
                    generated.append(
                        {
                            "id": f"analog-{len(generated) + 1:04d}",
                            "name": f"analog-{len(generated) + 1:04d}",
                            "smiles": smiles,
                            "input_smiles": smiles,
                            "heavy_atoms": mol.GetNumHeavyAtoms(),
                            "source_index": len(generated) + 1,
                        }
                    )
                if len(generated) >= limit:
                    break

        if not generated:
            return ToolResult(
                output=f"一个都没生成（试了 {attempted} 个组合，跳过 {skipped} 个）。"
                "这一组的核心与基团可能互相接不上，换一组试试。",
                failed=True,
            )

        params = {
            "scaffold": str(entry.handle),
            "group": group,
            "max": limit,
            "max_mw": max_mw,
            "max_logp": max_logp,
        }
        stem = str(arguments.get("name") or f"analogs-g{group}")
        try:
            target, reused = products.content_dir(
                ligand.ligands_dir() / "analogs", stem, params,
                (ligand.MANIFEST_FILE, ligand.CSV_FILE, PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(output=f"建产物目录失败：{error}", failed=True)

        handle = ""
        if reused:
            existing = ledger.find(
                kind="ligandset", fingerprint=fingerprint_path(target), include_archived=True
            )
            for candidate in existing:
                if str((candidate.meta or {}).get("tool") or "") == "enumerate_analogs":
                    handle = str(candidate.handle)
                    break

        if not handle:
            records = [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "smiles": row["smiles"],
                    "input_smiles": row["input_smiles"],
                    "heavy_atoms": row["heavy_atoms"],
                    "source_index": row["source_index"],
                    "pchembl_value": "",
                }
                for row in generated
            ]
            buffer = io.StringIO()
            writer = csv.DictWriter(
                buffer, fieldnames=list(ligand.CSV_COLUMNS), lineterminator="\n",
                extrasaction="ignore",
            )
            writer.writeheader()
            writer.writerows(records)
            manifest = {
                "kind": "ligandset",
                "stage": "raw",
                "tool": "enumerate_analogs",
                "source": {"handle": str(entry.handle), "group": group,
                           "members": sorted(members)},
                "params": params,
                "counts": {"generated": len(generated), "attempted": attempted,
                           "skipped": skipped},
            }
            try:
                products.write_text_atomic(target / ligand.CSV_FILE, buffer.getvalue())
                products.write_json_atomic(target / ligand.MANIFEST_FILE, manifest)
                products.write_json_atomic(target / PARAMS_FILE, params)
            except OSError as error:
                return ToolResult(output=f"写产物失败：{error}", failed=True)
            registered = ledger.add(
                "ligandset",
                path=target,
                summary=f"枚举类似物 · 第 {group} 组 · {len(generated)} 个",
                fingerprint=fingerprint_path(target),
                parents=[entry.handle],
                meta={
                    "kind": "ligandset",
                    "stage": "raw",
                    "tool": "enumerate_analogs",
                    "source": {"handle": str(entry.handle), "group": group},
                    "counts": manifest["counts"],
                    "file": ligand.CSV_FILE,
                    "manifest": ligand.MANIFEST_FILE,
                },
                link_current_receptor=False,
            )
            handle = str(registered.handle)

        return ToolResult(
            output=_render_analogs(handle, len(generated), attempted, skipped, target),
            meta={"handle": handle, "count": len(generated), "skipped": skipped,
                  "reused": bool(handle) and reused},
        )


# ---------------------------------------------------------------------------
# 实验回填
# ---------------------------------------------------------------------------
_VALUE = re.compile(r"^\s*(>=|<=|>|<|=)?\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*$")


def parse_value(raw: str) -> tuple[float, str] | None:
    """`>10000` / `<1` / `12.5` → `(数值, 限定符)`。读不出就返回 None。"""
    match = _VALUE.match(str(raw or ""))
    if match is None:
        return None
    qualifier = match.group(1) or "="
    try:
        value = float(match.group(2))
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return value, qualifier


ASSAY_COLUMNS: tuple[str, ...] = (
    "molecule", "value", "qualifier", "assay", "campaign", "recorded_at",
)

# 预期里那个「比较号 + 数值」。`IC50 < 100 nM` → ("<", 100.0)。
_EXPECTED_NUMBER = re.compile(r"([<>≤≥~=]{1,2})\s*([0-9]+(?:\.[0-9]+)?)")
# 预期里只给了一个数（`IC50 100 nM`）时的读法：按「不高于」。
_BARE_NUMBER = re.compile(r"([0-9]+(?:\.[0-9]+)?)")


def parse_expected(text: str) -> tuple[str, float] | None:
    """从预期里取出「比较号 + 阈值」。取不到返回 None。

    取不到不是错——有些假设本来就没有数值预期（「对照组无活性」）。那时回填只能说
    「判不了」，而不是替它判一个。**不要**把没有阈值的预期默认成达标：
    那是把「没法验证」写成了「已验证」，比不判更坏。
    """
    raw = str(text or "")
    match = _EXPECTED_NUMBER.search(raw)
    if match is not None:
        op = {"≤": "<=", "≥": ">=", "=": "="}.get(match.group(1), match.group(1))
        try:
            return op, float(match.group(2))
        except ValueError:
            return None
    bare = _BARE_NUMBER.search(raw)
    if bare is None:
        return None
    try:
        return "<=", float(bare.group(1))
    except ValueError:
        return None


def judge_measurement(value: float, qualifier: str, op: str, threshold: float) -> str:
    """一条实测与预期比：`pass` / `fail` / `unknown`。

    **限定符决定能不能下结论**：实测写的是 `>10000`（真值比这个大），而预期是
    `< 100`——这一条判 fail 是稳的（真值只会更大）；反过来实测 `<1`、预期 `<100`，
    真值可能更小也可能更大，只能算 unknown。把 unknown 当 pass 就是自欺。
    """
    if op == "~":
        low, high = threshold * 0.5, threshold * 1.5
        if qualifier == "=":
            return "pass" if low <= value <= high else "fail"
        if qualifier == ">" and value > high:
            return "fail"
        if qualifier == "<" and value < low:
            return "fail"
        return "unknown"
    if op in ("<", "<="):
        if qualifier == "=":
            return "pass" if value <= threshold else "fail"
        if qualifier == ">":
            return "fail" if value > threshold else "unknown"
        if qualifier == "<":
            return "pass" if value <= threshold else "unknown"
        return "unknown"
    if op in (">", ">="):
        if qualifier == "=":
            return "pass" if value >= threshold else "fail"
        if qualifier == "<":
            return "fail" if value < threshold else "unknown"
        if qualifier == ">":
            return "pass" if value >= threshold else "unknown"
        return "unknown"
    return "unknown"


def _judge_batch(
    expected: str, received: dict[str, dict[str, Any]], assay: str
) -> tuple[str, list[str]]:
    """把一批实测与预期比一遍，返回 (状态, 报告行)。"""
    parsed = parse_expected(expected)
    if parsed is None:
        return "inconclusive", [
            f"预期里取不到阈值（{expected}），这一批判不了真假。"
            "把预期写成「< 100 nM」这种形式，下一次回填就能自动结案。"
        ]
    op, threshold = parsed
    passed: list[str] = []
    failed: list[str] = []
    unknown: list[str] = []
    for molecule, row in sorted(received.items()):
        verdict = judge_measurement(
            float(row["value"]), str(row["qualifier"]), op, threshold
        )
        shown = f"{molecule} {row['qualifier'] if row['qualifier'] != '=' else ''}{row['value']:g}"
        if verdict == "pass":
            passed.append(shown)
        elif verdict == "fail":
            failed.append(shown)
        else:
            unknown.append(shown)

    lines = [f"预期：{assay} {op} {threshold:g}；本批实测 {len(received)} 条"]
    if passed:
        lines.append(f"  达标 {len(passed)} 条：{'、'.join(passed[:5])}"
                     + ("……" if len(passed) > 5 else ""))
    if failed:
        lines.append(f"  不达标 {len(failed)} 条：{'、'.join(failed[:5])}"
                     + ("……" if len(failed) > 5 else ""))
    if unknown:
        lines.append(
            f"  判不了 {len(unknown)} 条：{'、'.join(unknown[:5])}"
            + ("……" if len(unknown) > 5 else "")
            + "（限定符只给出一侧边界，结论要更多数据）"
        )
    if passed:
        status = "supported"
        lines.append("结论：supported——至少一条实测落在预期一侧。")
    elif failed and not unknown:
        status = "refuted"
        lines.append("结论：refuted——本批全部落在预期的另一侧。")
    else:
        status = "inconclusive"
        lines.append("结论：inconclusive——本批还判不出真假。")
    return status, lines


class RecordAssayTool(Tool):
    """把用户测回来的实验数据记进运行目录。"""

    spec = ToolSpec(
        name="record_assay",
        description=(
            "用户测回来的这批数据怎么记，假设能不能结案？\n"
            "输入：file 填实验数据 CSV（至少要有分子标识与数值两列）；campaign 与 assay 定这张表；batch 填这一批的配体集。\n"
            "输出：写进 runs/<campaign>/assay.csv；给了 hypothesis 就逐条比预期，返回达标、不达标与判不了各几条，并改假设状态。\n"
            "边界：同一个分子与测定的重复记录保留最新一条，旧值进 assay-history.csv；写盘是原子的，别的 campaign 一个字节都不动。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "实验数据 CSV 的路径"},
                "campaign": {"type": "string", "description": "项目名，落 runs/<campaign>/"},
                "assay": {"type": "string", "description": "测定类型，如 IC50"},
                "hypothesis": {
                    "type": "string",
                    "description": (
                        "要结案的假设编号（hyp#1）。给了就按它的 expected 与这批实测比，"
                        "自动改状态；不给只记数据"
                    ),
                },
                "batch": {
                    "type": "string",
                    "description": (
                        "这一批候选的 handle（pick_diverse 的产物，或候选表）。给了就算本批的账："
                        "实测几个、未测哪几个、达标几个、产出率多少"
                    ),
                },
            },
            "required": ["file", "campaign", "assay"],
            "additionalProperties": False,
        },
    )
    primary_argument = "campaign"
    context_argument = "ledger"
    # 只在给了 `hypothesis` 时用得上；声明在这里是为了让内核把它塞进来，
    # 而不是让工具自己去会话上翻。
    task_argument = "state"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：record_assay 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        raw_path = str(arguments.get("file") or "").strip()
        campaign = str(arguments.get("campaign") or "").strip()
        assay = str(arguments.get("assay") or "").strip()
        if not raw_path or not campaign or not assay:
            return ToolResult(
                output="缺少参数：file（CSV 路径）、campaign（项目名）、assay（测定类型）都要给。",
                failed=True,
            )
        # 假设要在**写盘之前**确认存在：写到一半才发现编号写错，数据已经落盘，
        # 调用方看到的却是一条失败——两边对不上。
        state: TaskState = arguments.get("state")
        hypothesis = None
        hypothesis_id = str(arguments.get("hypothesis") or "").strip()
        if hypothesis_id:
            hypothesis = state.find_hypothesis(hypothesis_id)
            if hypothesis is None:
                known = "、".join(item.id for item in state.hypotheses) or "（还没有任何假设）"
                return ToolResult(
                    output=(
                        f"没有 {hypothesis_id} 这条假设，数据没有写入。现有：{known}。"
                        "先用 hypothesis(action=\"list\") 看编号。"
                    ),
                    failed=True,
                )
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", campaign):
            return ToolResult(
                output=f"campaign 只能是字母数字与 . _ -（现在是 {campaign!r}）：它会当目录名用。",
                failed=True,
            )
        # 批次同样在写盘之前解析：编号写错时数据已经落盘、调用方却看到一条失败，
        # 两边对不上（与假设编号同一个理由）。
        batch_members: list[str] = []
        batch_handle = str(arguments.get("batch") or "").strip()
        if batch_handle:
            try:
                batch_entry = ledger.get(batch_handle)
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            try:
                batch_members = _batch_members(batch_entry)
            except ToolError as error:
                return ToolResult(output=str(error), failed=True)
            if not batch_members:
                return ToolResult(
                    output=f"{batch_entry.handle} 里没有任何分子，算不出这一批的账。",
                    failed=True,
                )
        path = Path(raw_path).expanduser()
        if not path.is_file():
            return ToolResult(output=f"找不到这个文件，或它不是普通文件：{path}", failed=True)
        try:
            text = path.read_text(encoding="utf-8-sig")
        except OSError as error:
            return ToolResult(output=f"读 {path} 失败（{type(error).__name__}：{error}）",
                              failed=True)

        first_line = text.splitlines()[0] if text.splitlines() else ""
        delimiter = "\t" if "\t" in first_line and "," not in first_line else ","
        reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
        fieldnames = [name for name in (reader.fieldnames or []) if name]
        lookup = {name.strip().lower(): name for name in fieldnames}
        molecule_key = next(
            (lookup[name] for name in ("molecule", "id", "compound", "molecule_id")
             if name in lookup),
            None,
        )
        value_key = next(
            (lookup[name] for name in ("value", "ic50", "activity", "measurement")
             if name in lookup),
            None,
        )
        if molecule_key is None or value_key is None:
            return ToolResult(
                output=(
                    f"CSV 里需要「分子标识」与「数值」两列，实际表头：{', '.join(fieldnames) or '（空）'}。"
                    "分子列认 molecule / id / compound，数值列认 value / ic50 / activity。"
                ),
                failed=True,
            )

        received: dict[str, dict[str, Any]] = {}
        skipped: list[dict[str, str]] = []
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        for index, row in enumerate(reader, start=2):
            molecule = str(row.get(molecule_key) or "").strip()
            parsed = parse_value(row.get(value_key) or "")
            if not molecule or parsed is None:
                skipped.append(
                    {"line": str(index), "molecule": molecule,
                     "raw": str(row.get(value_key) or "")}
                )
                continue
            value, qualifier = parsed
            received[molecule] = {
                "molecule": molecule,
                "value": value,
                "qualifier": qualifier,
                "assay": assay,
                "campaign": campaign,
                "recorded_at": stamp,
            }
        if not received:
            return ToolResult(
                output=(
                    f"{path.name} 里一条可用记录都没有（跳过 {len(skipped)} 条："
                    "分子列为空，或数值既不是数字也不带限定符）。"
                ),
                failed=True,
            )

        target = export.runs_dir() / campaign
        main_path = target / "assay.csv"
        history_path = target / "assay-history.csv"
        existing: dict[str, dict[str, Any]] = {}
        if main_path.is_file():
            try:
                with main_path.open(encoding="utf-8", newline="") as handle:
                    for row in csv.DictReader(handle):
                        if str(row.get("assay") or "") == assay and row.get("molecule"):
                            existing[str(row["molecule"])] = row
            except OSError as error:
                return ToolResult(output=f"读已有 assay.csv 失败：{error}", failed=True)

        superseded = [existing[key] for key in received if key in existing]
        merged = dict(existing)
        merged.update(received)

        try:
            target.mkdir(parents=True, exist_ok=True)
            if superseded:
                new_history = not history_path.is_file()
                buffer = io.StringIO()
                writer = csv.DictWriter(buffer, fieldnames=list(ASSAY_COLUMNS),
                                        lineterminator="\n", extrasaction="ignore")
                if new_history:
                    writer.writeheader()
                writer.writerows(superseded)
                with history_path.open("a", encoding="utf-8", newline="") as handle:
                    handle.write(buffer.getvalue())
            buffer = io.StringIO()
            writer = csv.DictWriter(buffer, fieldnames=list(ASSAY_COLUMNS),
                                    lineterminator="\n", extrasaction="ignore")
            writer.writeheader()
            writer.writerows(sorted(merged.values(), key=lambda row: str(row["molecule"])))
            products.write_text_atomic(main_path, buffer.getvalue())
        except OSError as error:
            return ToolResult(output=f"写实验数据失败（{type(error).__name__}：{error}）",
                              failed=True)

        fingerprint = fingerprint_path(main_path)
        handle = ""
        existing_entries = ledger.find(
            kind="artifact", fingerprint=fingerprint, include_archived=True
        )
        for candidate in existing_entries:
            if str((candidate.meta or {}).get("kind") or "") == "assay":
                handle = str(candidate.handle)
                break
        if not handle:
            registered = ledger.add(
                "artifact",
                path=main_path,
                summary=f"实验数据 · {campaign} · {len(merged)} 条（{assay}）",
                fingerprint=fingerprint,
                meta={
                    "kind": "assay",
                    "stage": "assay",
                    "tool": "record_assay",
                    "campaign": campaign,
                    "assay": assay,
                    "file": "assay.csv",
                    "counts": {
                        "received": len(received),
                        "merged": len(merged),
                        "superseded": len(superseded),
                        "skipped": len(skipped),
                    },
                },
            )
            handle = str(registered.handle)

        lines = [
            f"实验数据已记录，登记为 {handle}。",
            f"本次收到 {len(received)} 条，表里现在共 {len(merged)} 条（{assay}）。",
        ]
        if superseded:
            lines.append(f"{len(superseded)} 条旧值被覆盖，原文进了 assay-history.csv。")
        if skipped:
            first = skipped[0]
            lines.append(
                f"跳过 {len(skipped)} 条（第一条：第 {first['line']} 行 "
                f"molecule={first['molecule'] or '（空）'} value={first['raw']!r}）"
            )
        lines.append(f"文件：{main_path}")
        judged = ""
        batch_counts: dict[str, Any] = {}
        if hypothesis is not None:
            judged, hypothesis_lines = _judge_batch(hypothesis.expected, received, assay)
            hypothesis.status = judged
            hypothesis.result_ref = handle
            state.version += 1
            lines.append("")
            lines.append(f"{hypothesis.id}（{hypothesis.label()}）：{hypothesis.claim}")
            lines.extend(hypothesis_lines)
        else:
            lines.append("下一步：把这些活性当参考集（build_reference_set 的输入），或做匹配分子对。")
        if batch_members:
            lines.append("")
            account_lines, batch_counts = _batch_account(
                batch_members, received, hypothesis
            )
            lines.extend(account_lines)
            lines.append("未测清单下一轮开头先看：补测比换一批便宜。")
        return ToolResult(
            output="\n".join(lines),
            meta={
                "handle": handle,
                "received": len(received),
                "merged": len(merged),
                "skipped": len(skipped),
                "superseded": len(superseded),
                "hypothesis": hypothesis.id if hypothesis is not None else "",
                "hypothesis_status": judged,
                "batch": batch_counts,
            },
        )


class SarTool(Tool):
    """按 action 分派骨架分组、共同子结构、匹配分子对与类似物枚举。"""

    spec = ToolSpec(
        name="sar",
        description=(
            "这批分子能分成哪些骨架组、共有的子结构是什么，哪些只差一处基团，或者这个骨架还能怎么改？\n"
            "输入：action=groups 填 source（候选表或配体集），可选 level、min_size；"
            "action=mcs 填 source，可选 min_atoms、timeout；"
            "action=pairs 填 source（带分数的候选表），可选 max_cut、min_delta；"
            "action=enumerate 填 scaffold（groups 的产物）与 group，可选 max、max_mw、max_logp。\n"
            "输出：groups 给每组的分子数与代表分子；mcs 给共同子结构与覆盖不到的分子及原因；"
            "pairs 给匹配分子对与两侧分数差；enumerate 给新配体集，可直接进 prepare_ligands。\n"
            "边界：这是二维骨架，三维形状用 pose；pairs 只做单侧切分；"
            "只有用户要新分子时才用 enumerate，枚举结果没有算过活性，只是结构上成立。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["groups", "mcs", "pairs", "enumerate"],
                    "description": "groups 骨架分组；mcs 共同子结构；pairs 匹配分子对；enumerate 枚举类似物",
                },
                "source": {
                    "type": "string",
                    "description": "groups / mcs / pairs 的输入：候选表或配体集 handle",
                },
                "level": {
                    "type": "string",
                    "description": "action=groups：murcko（默认，保留元素）/ generic（杂原子抹成碳）",
                },
                "min_size": {
                    "type": "integer",
                    "description": "action=groups：小于它的组不单列，默认 2",
                },
                "min_atoms": {
                    "type": "integer",
                    "description": f"action=mcs：共同子结构至少几个原子，默认 {DEFAULT_MCS_ATOMS}",
                },
                "timeout": {
                    "type": "integer",
                    "description": f"action=mcs：每次最多算几秒，默认 {DEFAULT_MCS_TIMEOUT}",
                },
                "max_cut": {
                    "type": "integer",
                    "description": "action=pairs：单侧最多切几个键，默认 10（切得越多越慢）",
                },
                "min_delta": {
                    "type": "number",
                    "description": "action=pairs：分数变化下限，默认 0.5",
                },
                "scaffold": {
                    "type": "string",
                    "description": "action=enumerate：groups 的产物 handle",
                },
                "group": {
                    "type": "integer",
                    "description": "action=enumerate：用第几组（从 1 开始，对应 groups 返回的序号）",
                },
                "max": {
                    "type": "integer",
                    "description": f"action=enumerate：最多生成多少，默认 200，上限 {MAX_ANALOGS}",
                },
                "max_mw": {"type": "number", "description": "action=enumerate：分子量上限；不给则不筛"},
                "max_logp": {"type": "number", "description": "action=enumerate：logP 上限；不给则不筛"},
                "top": {
                    "type": "integer",
                    "description": f"groups 默认 20、mcs 默认 10、pairs 默认 50，上限 {MAX_TOP}",
                },
                "name": {"type": "string", "description": "显示名，只影响产物目录名"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    )
    primary_argument = "source"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        action = str(arguments.get("action") or "").strip().lower()
        if action in ("groups", "mcs"):
            inner = dict(arguments)
            inner["mode"] = action
            return await ScaffoldAnalysisTool().run(inner)
        if action == "pairs":
            return await MatchedPairsTool().run(arguments)
        if action == "enumerate":
            return await EnumerateAnalogsTool().run(arguments)
        return ToolResult(
            output="action 只认 groups / mcs / pairs / enumerate：分组用 groups，共同子结构用 mcs，"
            "只差一处基团用 pairs，枚举新分子用 enumerate。",
            failed=True,
        )


def domain_tools() -> list[Tool]:
    return [SarTool(), RecordAssayTool()]


if __name__ == "__main__":  # pragma: no cover
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
